CREATE TABLE xianyu_tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  target_id INTEGER NOT NULL,
  slot TEXT,
  active_since TEXT NOT NULL,
  deadline INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'queued',
  lease TEXT,
  lease_until INTEGER,
  error TEXT,
  UNIQUE (target_id, slot)
);
--> statement-breakpoint
CREATE UNIQUE INDEX xianyu_open_refresh ON xianyu_tasks(target_id)
  WHERE slot IS NULL AND state IN ('queued','leased','saving');
--> statement-breakpoint
CREATE INDEX xianyu_ready ON xianyu_tasks(state, deadline, id);
