-- Directory: the source of truth for whether a photo exists and where it lives.

CREATE TABLE photos (
  id           TEXT PRIMARY KEY,                 -- 16 hex chars (64-bit key)
  status       TEXT NOT NULL DEFAULT 'live'
               CHECK (status IN ('live', 'deleted')),
  replicas     TEXT[] NOT NULL,                  -- stores holding it, e.g. {store1,store2}
  content_type TEXT NOT NULL DEFAULT 'image/webp',
  width        INT,
  height       INT,
  full_bytes   INT,
  thumb_bytes  INT,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  deleted_at   TIMESTAMPTZ
);

-- A delete a store missed (down or cut off); web retries it.
CREATE TABLE pending_deletes (
  photo_id TEXT NOT NULL,
  store    TEXT NOT NULL,
  PRIMARY KEY (photo_id, store)
);

-- A replica a store missed at upload time; web copies it over later.
CREATE TABLE pending_copies (
  photo_id TEXT NOT NULL,
  store    TEXT NOT NULL,
  PRIMARY KEY (photo_id, store)
);
