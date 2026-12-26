"""Offline coverage of article construction and optional local model inference."""

import json
import math
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path

from fridica_scholar.embedding import (
    block_text,
    crop_block,
    embed_article,
    load_encoder,
    load_reranker,
    style_text,
)
from fridica_scholar.models import normalized_mean

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/p4/example/out"


def uncertain_attributes():
    """Synthetic equation and figure evidence for the example article."""

    def fact(name, status, value, sources, reason):
        return {
            "name": name,
            "status": status,
            "value": value,
            "sources": sources,
            "reason": reason,
        }

    equation = [
        fact("text", "unknown", None, [], "Sign missing"),
        fact("latex", "inferred", "-rho", ["p1b3"], "Dimensions"),
        fact("symbol.rho", "observed", "rho", ["p1b4"], "Visible"),
    ]
    figure = [
        fact("scale", "unknown", None, [], "Blurred"),
        fact("peak", "inferred", "Hypothesis", ["p1b3"], "Trend"),
        fact("axis", "observed", "N", ["p1b5"], "Visible"),
        fact("panel_a.variable", "contextual", "Cloudiness", ["p1b3", "p1b7"], "Paragraphs"),
    ]
    return equation, figure


class EmbeddingTests(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads((EXAMPLE / "document.json").read_bytes())
        self.page = self.manifest["pages"][0]
        self.blocks = self.page["blocks"]
        self.png = (EXAMPLE / self.page["raster"]["path"]).read_bytes()

    def test_article_and_evidence(self):
        self.manifest["pages"].append({"state": "blank", "number": 2, "blocks": []})
        encoder = load_encoder("baseline", dimensions=128)
        vectors = dict(embed_article(self.manifest, {1: self.png}.__getitem__, encoder))
        self.assertEqual(
            set(vectors), {"article", "page:1", "style:1", *(b["id"] for b in self.blocks)}
        )
        for vector in vectors.values():
            self.assertEqual(len(vector), 128)
            self.assertAlmostEqual(math.hypot(*vector), 1.0)
        for a, b in zip(vectors["page:1"], vectors["article"]):
            self.assertAlmostEqual(a, b)
        self.assertNotEqual(vectors["style:1"], vectors["page:1"])
        self.assertIn("smoke", encoder.profile["revision"])
        self.assertIn("font=Times-Bold", style_text(self.page))
        self.assertIn("N_{\\mathrm{cloud}}", block_text(self.blocks[3]))
        self.assertIn("Equator", block_text(self.blocks[4]))
        self.assertIn("r3c3 data span 1x1 0.65", block_text(self.blocks[5]))
        figure = self.blocks[4]
        image = crop_block(self.png, self.page, figure)
        self.assertEqual(image.size, (864, 220))
        self.assertEqual(vectors["p1b5"], encoder.document(block_text(figure), image))
        self.assertNotEqual(vectors["p1b5"], encoder.document(block_text(figure)))
        encoder.close()
        reranker = load_reranker("baseline")
        self.assertGreater(
            reranker.score("Equator", block_text(figure), image),
            reranker.score("Equator", "unrelated passage"),
        )
        reranker.close()

    def test_unreadable_regions_keep_their_pixels_and_exclude_hypotheses(self):
        equation, figure = self.blocks[3:5]
        equation["content"].update(label=None, text=None, latex=None)
        figure["content"].update(caption=None, description=None, labels=[])
        equation["attributes"], figure_attrs = uncertain_attributes()
        figure["attributes"] = figure_attrs[:2]
        encoder = load_encoder("baseline", dimensions=128)
        self.addCleanup(encoder.close)
        vectors = dict(embed_article(self.manifest, {1: self.png}.__getitem__, encoder))
        for block, text in [(equation, "Equation"), (figure, "Figure")]:
            self.assertEqual(block_text(block), text)
            image = crop_block(self.png, self.page, block)
            self.assertEqual(vectors[block["id"]], encoder.document(text, image))
            self.assertNotEqual(vectors[block["id"]], encoder.document(text))
        equation["attributes"][1]["value"] = "+rho"
        figure["attributes"][0]["reason"] = "Obscured"
        self.assertEqual(
            vectors, dict(embed_article(self.manifest, {1: self.png}.__getitem__, encoder))
        )

    def test_figure_attributes_include_only_observations_and_sourced_context(self):
        figure = self.blocks[4]
        original = block_text(figure)
        _, figure["attributes"] = uncertain_attributes()
        self.assertEqual(
            block_text(figure),
            original + "\nObserved axis (p1b5) — N\nContextual panel_a.variable "
            "(p1b3, p1b7) — Cloudiness",
        )

    def test_split_paragraph_uses_context_but_keeps_each_block(self):
        left, figure, right = (self.blocks[i] for i in (2, 4, 6))
        left.update(id="p1b1", bbox_pt=[36, 458, 230, 485])
        figure.update(id="p1b2")
        right.update(id="p1b3", bbox_pt=[260, 330, 468, 365])
        left["content"]["text"] = "Internal waves"
        right["content"]["text"] = "depend on buoyancy."
        self.page["blocks"] = [left, figure, right]
        original = json.dumps(self.manifest)
        encoder = load_encoder("baseline", dimensions=128)
        self.addCleanup(encoder.close)
        self.assertEqual(encoder.profile["construction"], "scholar.article/1-blocks-v2")
        vectors = dict(embed_article(self.manifest, {1: self.png}.__getitem__, encoder))
        self.assertEqual(set(vectors), {"p1b1", "p1b2", "p1b3", "page:1", "style:1", "article"})
        claim = encoder.document("Internal waves depend on buoyancy.")
        self.assertEqual(vectors["p1b1"], claim)
        self.assertEqual(vectors["p1b3"], claim)
        crop = crop_block(self.png, self.page, figure)
        self.assertEqual(vectors["p1b2"], encoder.document(block_text(figure), crop))
        self.assertEqual(json.dumps(self.manifest), original)

    def test_equal_weight_per_modality_then_per_page(self):
        class TextEncoder:
            def __init__(self):
                self.profile = {"multimodal": False}

            def document(self, text, image):
                assert image is None
                return [1.0, 0.0] if text.startswith("Equation") else [0.0, 1.0]

        self.page["blocks"] = self.blocks[:4]  # Three text blocks and one equation.
        other = {**self.page, "number": 2, "blocks": [{**self.blocks[0], "id": "p2b1"}]}
        self.manifest["pages"].append(other)
        vectors = dict(
            embed_article(self.manifest, lambda n: self.fail("unexpected PNG read"), TextEncoder())
        )
        self.assertAlmostEqual(vectors["page:1"][0], math.sqrt(0.5))
        self.assertAlmostEqual(vectors["article"][0], math.sin(math.pi / 8))

    def test_reject_bad_inputs_without_fallback(self):
        with self.assertRaisesRegex(ValueError, "digest"):
            crop_block(self.png + b"!", self.page, self.blocks[0])
        for vectors in ([], [[math.nan]], [[math.inf]], [[1], [-1]], [[1], [1, 2]]):
            with self.assertRaises(ValueError):
                normalized_mean(vectors)
        with self.assertRaisesRegex(ValueError, "local"):
            load_encoder("Qwen/Qwen3-Embedding-8B")
        with self.assertRaisesRegex(ValueError, "dimensions"):
            load_encoder("baseline", dimensions=0)
        self.page["state"] = "partial"
        with self.assertRaisesRegex(ValueError, "incomplete"):
            list(embed_article(self.manifest, None, load_encoder("baseline")))


@unittest.skipUnless(find_spec("transformers"), "requires [worker]")
class LocalCheckpointTests(unittest.TestCase):
    """Generate tiny random safetensors locally. No downloads or GPU required."""

    def setUp(self):
        import transformers as hf
        from tokenizers import Tokenizer, models, pre_tokenizers

        self.hf = hf
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        tokens = [
            "<|endoftext|>",
            "<|vision_start|>",
            "<|vision_end|>",
            "<|image_pad|>",
            "<|video_pad|>",
            "yes",
            "no",
            "cloud",
            "cover",
        ]
        raw = Tokenizer(models.WordLevel({t: i for i, t in enumerate(tokens)}, unk_token=tokens[0]))
        raw.pre_tokenizer = pre_tokenizers.Whitespace()
        self.tokenizer = hf.Qwen2TokenizerFast(
            tokenizer_object=raw, additional_special_tokens=tokens[1:5]
        )
        self.config = {
            "vocab_size": len(tokens),
            "hidden_size": 64,
            "intermediate_size": 32,
            "num_hidden_layers": 1,
            "num_attention_heads": 2,
            "num_key_value_heads": 2,
            "head_dim": 32,
            "max_position_embeddings": 1024,
        }

    def test_text_windows_dimension_and_revision(self):
        hf = self.hf
        self.tokenizer.save_pretrained(self.path)
        hf.Qwen3Model(hf.Qwen3Config(**self.config)).save_pretrained(self.path)
        encoder = load_encoder(self.path, dimensions=32, revision="fixture")
        self.assertEqual(encoder.profile["revision"], "fixture")
        self.assertFalse(encoder.profile["multimodal"])
        self.assertEqual(len(encoder.query("cloud")), 32)
        prefix = "cloud " * 1100
        self.assertNotEqual(encoder.document(prefix), encoder.document(prefix + "cover"))
        with self.assertRaisesRegex(ValueError, "context"):
            encoder.query(prefix)
        encoder.close()
        with self.assertRaisesRegex(RuntimeError, "closed"):
            encoder.query("cloud")
        with self.assertRaisesRegex(ValueError, "dimensions"):
            load_encoder(self.path, dimensions=12)

    def test_corrupt_safetensors_can_fall_back_to_lexical(self):
        from unittest.mock import Mock

        from fridica_scholar.semantic import SemanticLibrary

        self.tokenizer.save_pretrained(self.path)
        self.hf.Qwen3Config(**self.config).save_pretrained(self.path)
        (self.path / "model.safetensors").write_bytes(b"incomplete")
        client = SemanticLibrary(token="test")
        client._request = Mock(return_value={"results": []})
        result = client.search("cloud", encoder=self.path)
        self.assertEqual(result["fallback"], "encoder_unavailable")
        self.assertNotIn("vector", client._request.call_args.args[2])

    def test_alternate_text_model(self):
        hf = self.hf
        self.tokenizer.save_pretrained(self.path)
        hf.BertModel(hf.BertConfig(**self.config)).save_pretrained(self.path)
        encoder = load_encoder(self.path)
        self.assertEqual(encoder.profile["pooling"], "mean")
        self.assertEqual(len(encoder.document("cloud cover")), 64)
        encoder.close()
        with self.assertRaisesRegex(ValueError, "dimensions"):
            load_encoder(self.path, dimensions=32)

    def test_visual_document_and_reranking(self):
        from PIL import Image

        hf = self.hf
        processor = hf.Qwen3VLProcessor(
            image_processor=hf.Qwen2VLImageProcessor(patch_size=16),
            video_processor=hf.Qwen3VLVideoProcessor(),
            tokenizer=self.tokenizer,
            chat_template=(
                "{% for part in messages[1].content %}{% if part.type == 'image' %}"
                "<|vision_start|><|image_pad|><|vision_end|>"
                "{% else %}{{part.text}}{% endif %}{% endfor %}"
            ),
        )
        processor.save_pretrained(self.path)
        config = hf.Qwen3VLConfig(
            text_config=dict(
                **self.config, rope_scaling={"rope_type": "default", "mrope_section": [6, 5, 5]}
            ),
            vision_config={
                "depth": 1,
                "hidden_size": 32,
                "intermediate_size": 64,
                "num_heads": 2,
                "patch_size": 16,
                "out_hidden_size": 64,
                "num_position_embeddings": 16,
                "deepstack_visual_indexes": [],
            },
            vision_start_token_id=1,
            vision_end_token_id=2,
            image_token_id=3,
            video_token_id=4,
        )
        hf.Qwen3VLForConditionalGeneration(config).save_pretrained(self.path)
        image = Image.new("RGB", (120, 80), "red")
        encoder = load_encoder(self.path)
        self.assertTrue(encoder.profile["multimodal"])
        self.assertNotEqual(encoder.document("cloud", image), encoder.document("cloud"))
        self.assertAlmostEqual(math.hypot(*encoder.query("cloud")), 1)
        encoder.close()
        reranker = load_reranker(self.path)
        self.assertTrue(0 <= reranker.score("cloud", "cover", image) <= 1)
        self.assertTrue(0 <= reranker.score("cloud", "cover") <= 1)
        reranker.close()
