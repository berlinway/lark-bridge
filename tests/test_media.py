import os

from lark_bridge.media import prune


def test_prune_removes_old_files_and_empty_dirs(tmp_path):
    old = tmp_path / "ops" / "om_1" / "image.png"
    new = tmp_path / "ops" / "om_2" / "app.log"
    for f in (old, new):
        f.parent.mkdir(parents=True)
        f.write_text("x")
    now = 10_000_000.0
    os.utime(old, (now - 8 * 86400, now - 8 * 86400))
    os.utime(new, (now - 1 * 86400, now - 1 * 86400))
    assert prune(tmp_path, 7, now=now) == 1
    assert not old.exists() and not old.parent.exists()
    assert new.exists()
    assert tmp_path.exists()


def test_prune_disabled_or_missing_dir(tmp_path):
    f = tmp_path / "a"
    f.write_text("x")
    os.utime(f, (0, 0))
    assert prune(tmp_path, 0) == 0 and f.exists()
    assert prune(tmp_path / "nope", 7) == 0
