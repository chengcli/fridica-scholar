-- Each old manager library can be claimed once by an explicit owner.
-- The ledger survives detachment of every individual source in a connection.
CREATE TABLE scholar_legacy_ownership (
    manager text NOT NULL,
    library text NOT NULL,
    library_id uuid NOT NULL,
    connection_id uuid NOT NULL,
    adopted_by name NOT NULL DEFAULT current_user,
    adopted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (manager,library),
    FOREIGN KEY (library_id,connection_id,manager,library)
        REFERENCES scholar_connections(library_id,id,manager,library)
);

-- No runtime policies. Only the schema owner operates the adoption helper.
ALTER TABLE scholar_legacy_ownership ENABLE ROW LEVEL SECURITY;
