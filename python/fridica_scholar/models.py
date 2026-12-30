"""Offline model adapters. Import torch and Transformers only for a local checkpoint."""

import hashlib
import math
import re
from collections.abc import Iterable
from pathlib import Path

_TASK = "Given a search query, retrieve relevant scholarly passages or images."
_PROFILE = {
    "construction": "scholar.article/1-blocks-v2",
    "aggregation": "unit-mean-per-window-kind-page-v1",
    "normalization": "l2",
    "metric": "cosine",
}


def _normalize(vector: list[float]) -> list[float]:
    norm = math.hypot(*vector)
    if not norm or not math.isfinite(norm):
        raise ValueError("Expected a finite, nonzero embedding")
    return [x / norm for x in vector]


def normalized_mean(vectors: Iterable[list[float]]) -> list[float]:
    """The normalized sum equals the normalized mean for a nonempty set."""
    items = iter(vectors)
    total = next(items, [])
    for vector in items:
        total = [a + b for a, b in zip(total, vector, strict=True)]
    return _normalize(total)


class _Baseline:
    """A deterministic smoke test for the pipeline, without semantic inference."""

    def __init__(self, dimensions):
        self.profile = {
            **_PROFILE,
            "model": "baseline",
            "revision": "smoke-terms-rgb-v1",
            "multimodal": True,
            "dimensions": dimensions,
        }

    def document(self, text, image=None):
        vector = [0.0] * self.profile["dimensions"]

        def add(feature, weight):
            key = hashlib.blake2b(feature.encode(), digest_size=8).digest()
            vector[int.from_bytes(key, "big") % len(vector)] += weight

        for term in re.findall(r"\w+|[^\w\s]", text.casefold()):
            add(term, 1.0)
        if image is not None:
            pixels = image.convert("RGB").resize((8, 8)).load()
            for y in range(8):
                for x in range(8):
                    add(f"rgb:{x}:{y}:{pixels[x, y]}", 0.125)
        return _normalize(vector)

    def query(self, text):
        return self.document(text)

    def score(self, query, text, image=None):
        return math.fsum(a * b for a, b in zip(self.query(query), self.document(text, image)))

    def close(self):
        pass


def _checkpoint_digest(path):
    """Identify actual weights and processing files independently of the host path."""
    digest = hashlib.sha256()
    for file in sorted(path.iterdir()):
        if file.suffix in {".json", ".jinja", ".txt", ".model", ".safetensors"}:
            digest.update(file.name.encode() + b"\0")
            part = hashlib.sha256()
            with file.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    part.update(chunk)
            digest.update(part.digest())
    return digest.hexdigest()


def _windows(text, tokenizer, width):
    """Slice original Unicode strings, including any gaps in tokenizer offsets."""
    offsets = tokenizer(
        text, add_special_tokens=False, truncation=False, return_offsets_mapping=True, verbose=False
    )["offset_mapping"]
    start = 0
    overlap = min(64, width // 8)
    while start + width < len(offsets):
        left = offsets[start][0] if start else 0
        right = max(offsets[start + width - 1][1], offsets[start + width][0])
        yield text[left:right]
        start += width - overlap
    yield text[offsets[start][0] :] if start else text


def _image_input(image):
    # Keep a full view, including extreme aspect ratios that Qwen cannot resize directly.
    from PIL import Image, ImageOps

    image = image.copy()
    image.thumbnail((1344, 1344), Image.Resampling.LANCZOS)
    return ImageOps.expand(
        image, (0, 0, max(0, 32 - image.width), max(0, 32 - image.height)), "white"
    )


class _LocalModel:
    def __init__(self, model, device, dimensions, revision, *, rerank, bfloat16=False):
        path = Path(model).expanduser().resolve()
        if not path.is_dir() or not (path / "config.json").is_file():
            raise ValueError("Provide a local Transformers checkpoint directory")
        if not any(path.glob("*.safetensors")) or (path / "adapter_config.json").exists():
            raise ValueError("Provide a complete local safetensors checkpoint")
        try:
            import torch
            import transformers as hf
            from safetensors import SafetensorError
        except ImportError as exc:
            raise RuntimeError("Install fridica-scholar[worker] to load local weights") from exc

        self.device = torch.device(device)
        if self.device.type == "cuda" and not torch.cuda.is_available():
            raise RuntimeError("CUDA is unavailable on this host")
        dtype = torch.bfloat16 if self.device.type == "cuda" or bfloat16 else torch.float32
        offline = {"local_files_only": True, "trust_remote_code": False}
        config = hf.AutoConfig.from_pretrained(path, **offline)
        visual = config.model_type == "qwen3_vl"
        self.qwen = visual or config.model_type == "qwen3"
        if rerank and not visual:
            raise ValueError("The reranker requires Qwen3-VL-Reranker weights")
        if visual:
            self.processor = hf.AutoProcessor.from_pretrained(path, use_fast=True, **offline)
            self.tokenizer = self.processor.tokenizer
            # Encoder snapshots can omit the language-model head. Only the
            # reranker needs its learned yes/no logits.
            model_type = hf.Qwen3VLForConditionalGeneration if rerank else hf.Qwen3VLModel
        else:
            self.tokenizer = hf.AutoTokenizer.from_pretrained(path, **offline)
            model_type = hf.AutoModel
        if not self.tokenizer.is_fast:
            raise ValueError("A fast tokenizer with character offsets is required")
        text_config = config.text_config if visual else config
        native = text_config.hidden_size
        if dimensions is None:
            dimensions = min(1024, native) if self.qwen else native
        if dimensions != native and not (
            self.qwen and (64 if visual else 32) <= dimensions < native
        ):
            raise ValueError(f"Unsupported dimensions for this model (native width {native})")
        self.context = min(
            32768, text_config.max_position_embeddings, self.tokenizer.model_max_length
        )
        self.width = min(512, self.context - self.tokenizer.num_special_tokens_to_add())
        if self.width <= 0:
            raise ValueError("Model has no usable text context")
        self.profile = {
            **_PROFILE,
            "model": config.model_type,
            "revision": revision,
            "sha256": _checkpoint_digest(path),
            "transformers": hf.__version__,
            "precision": str(dtype),
            "dimensions": dimensions,
            "multimodal": visual,
            "context": self.context,
            "window": self.width,
            "overlap": min(64, self.width // 8),
            "instruction": _TASK if self.qwen else None,
            "pooling": "last" if self.qwen else "mean",
            "reranker": rerank,
        }
        if visual and not rerank:
            # Published checkpoints use the outer generation model's namespace.
            offline["key_mapping"] = {r"^model\.": ""}
        try:
            weights, info = model_type.from_pretrained(
                path,
                config=config,
                use_safetensors=True,
                dtype=dtype,
                output_loading_info=True,
                **offline,
            )
        except SafetensorError:
            raise ValueError("Invalid local safetensors checkpoint") from None
        # Never silently serve embeddings from a partially initialized backbone.
        missing = [k for k in info["missing_keys"] if not k.startswith("pooler.")]
        if missing:
            raise ValueError(f"Incomplete checkpoint, missing {missing[0]}")
        if rerank:
            vocab = self.tokenizer.get_vocab()
            logits = weights.lm_head.weight.detach()
            self.head = (logits[vocab["yes"]] - logits[vocab["no"]]).to(self.device)
        self.model = (weights.model if rerank else weights).eval().to(self.device)

    def close(self):
        self.model = self.head = None
        if self.device.type == "cuda":
            import torch

            torch.cuda.empty_cache()

    def _visual_inputs(self, text, image, query, pair):
        # Construct the image placeholder ourselves. Never resolve file or URL
        # references from an article or a query.
        content = []
        system = _TASK if query else "Represent the user's input."
        if pair is not None:
            system = 'Judge whether the Document answers the Query following the Instruct. Answer "yes" or "no".'
            content.append(
                {"type": "text", "text": f"<Instruct>: {_TASK}<Query>: {pair}\n<Document>:"}
            )
        if image is not None:
            content.append({"type": "image"})
        content.append({"type": "text", "text": text})
        prompt = self.processor.apply_chat_template(
            [
                {"role": "system", "content": [{"type": "text", "text": system}]},
                {"role": "user", "content": content},
            ],
            add_generation_prompt=True,
            tokenize=False,
        )
        images = [_image_input(image)] if image is not None else None
        return self.processor(text=[prompt], images=images, return_tensors="pt", truncation=False)

    def _infer(self, text, image=None, *, query=False, pair=None):
        import torch

        if self.model is None:
            raise RuntimeError("Model has been closed")
        if self.qwen:
            text = text.replace("<|", "< |")
        if self.profile["multimodal"]:
            inputs = self._visual_inputs(text, image, query, pair)
        else:
            if image is not None:
                raise ValueError("Text encoder cannot process an image")
            if query and self.qwen:
                text = f"Instruct: {_TASK}\nQuery: {text}"
            inputs = self.tokenizer(text, return_tensors="pt", truncation=False)
        if not 0 < inputs["input_ids"].shape[-1] <= self.context:
            raise ValueError("Input including prompt and image must fit the model context")
        with torch.inference_mode():
            hidden = self.model(**inputs.to(self.device)).last_hidden_state[0]
            pooled = hidden[-1] if self.qwen else hidden.mean(dim=0)
            if pair is not None:
                score = torch.sigmoid(torch.dot(pooled.float(), self.head.float())).item()
                if not math.isfinite(score):
                    raise ValueError("Non-finite reranker score")
                return score
            return _normalize(pooled[: self.profile["dimensions"]].float().tolist())

    def query(self, text):
        return self._infer(text, query=True)

    def document(self, text, image=None):
        return normalized_mean(
            self._infer(window, image) for window in _windows(text, self.tokenizer, self.width)
        )

    def score(self, query, text, image=None):
        return max(
            self._infer(window, image, pair=query.replace("<|", "< |"))
            for window in _windows(text, self.tokenizer, self.width)
        )


def load_encoder(model, *, device="cpu", dimensions=None, revision=None, bfloat16=False):
    """Load reviewed local weights, or explicitly select the CPU smoke baseline."""
    if dimensions is not None and (type(dimensions) is not int or not 1 <= dimensions <= 16000):
        raise ValueError("Invalid vector dimensions")
    if model == "baseline":
        return _Baseline(dimensions or 256)
    return _LocalModel(model, device, dimensions, revision, rerank=False, bfloat16=bfloat16)


def load_reranker(model, *, device="cpu", revision=None):
    """Load after closing the encoder, so only one model occupies the device."""
    if model == "baseline":
        return _Baseline(256)
    return _LocalModel(model, device, None, revision, rerank=True)
