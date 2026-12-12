"""Smoke test: the src-layout package installs and imports cleanly."""


def test_package_imports():
    import brio_camera

    assert brio_camera.__version__
