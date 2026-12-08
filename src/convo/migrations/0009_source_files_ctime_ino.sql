-- Record each transcript's inode change time and inode number.
--
-- Intake skips a file whose stat matches the one recorded at its last index,
-- without reading it. Size and mtime alone miss a rewrite at the same size
-- whose mtime was put back (`touch -r`, `os.utime`). On POSIX systems a write
-- or an mtime change always moves the change time, and a file replaced by a
-- rename has a new inode, so checking both catches that rewrite.
--
-- NULL until a file is next hashed: a row without them never passes the
-- stat check, so each existing transcript is read once more after upgrade.
-- Additive only: two nullable columns, no table rebuilt, no trigger fires.

ALTER TABLE source_files ADD COLUMN ctime_ns INTEGER;
ALTER TABLE source_files ADD COLUMN ino INTEGER;
