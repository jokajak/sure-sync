-- Pre-migration SQLite schema, captured from SQLModel create_all on master.
-- Synthetic rows only.
CREATE TABLE account (
    id INTEGER NOT NULL PRIMARY KEY,
    sure_account_id VARCHAR NOT NULL,
    bank_name VARCHAR NOT NULL,
    account_id VARCHAR NOT NULL,
    account_name VARCHAR NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    bank_id VARCHAR,
    notes VARCHAR
);

CREATE TABLE accountsync (
    id INTEGER NOT NULL PRIMARY KEY,
    account_id INTEGER NOT NULL,
    last_synced_at DATETIME NOT NULL,
    created_at DATETIME NOT NULL
);

CREATE TABLE "transaction" (
    id INTEGER NOT NULL PRIMARY KEY,
    account_id INTEGER NOT NULL,
    date VARCHAR NOT NULL,
    description VARCHAR NOT NULL,
    amount FLOAT NOT NULL,
    currency VARCHAR NOT NULL,
    nature VARCHAR NOT NULL,
    is_successful BOOLEAN NOT NULL,
    is_duplicate BOOLEAN NOT NULL,
    message VARCHAR,
    created_at DATETIME NOT NULL
);

INSERT INTO account VALUES (
    5, 'sure-fixture', 'Synthetic Bank', 'example', 'Fixture checking',
    '2024-01-01 00:00:00', '2024-01-01 00:00:00', NULL, NULL
);
INSERT INTO accountsync VALUES (
    9, 5, '2024-01-01 00:00:00', '2024-01-01 00:00:00'
);
INSERT INTO "transaction" VALUES (
    11, 5, '2024-01-01', 'Synthetic purchase', 12.34, 'USD', 'expense',
    1, 0, NULL, '2024-01-01 00:00:00'
);
