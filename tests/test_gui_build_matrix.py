"""Contract for testing all GUI bundles without tagging or publishing a release."""

from pathlib import Path

from apprestore_gui.updater import asset_name_for


WORKFLOW = (Path(__file__).resolve().parents[1] / ".github/workflows/gui-build.yml").read_text(
    encoding="utf-8"
)
WINDOWS, MACOS = WORKFLOW.split("  macos:\n", 1)


def test_gui_build_is_dispatchable_and_checks_bundles_before_upload():
    assert "  workflow_dispatch:\n" in WORKFLOW
    assert "  contents: read" in WORKFLOW
    assert "contents: write" not in WORKFLOW and "gh release" not in WORKFLOW
    for job in (WINDOWS, MACOS):
        assert job.index("python -m pip check") < job.index("python -m pytest -q")
        assert job.index("python -m pytest -q") < job.index("pyinstaller packaging/apprestore-gui.spec")
        assert job.index("python packaging/package_gui.py") < job.index("actions/upload-artifact@")
        assert '--expect-version "$version"' in job
        assert "if-no-files-found: error" in job
    assert "bash packaging/build-ipatool.sh windows-amd64" in WINDOWS
    asset = asset_name_for("win32", "AMD64")
    for suffix in ("", ".sha256"):
        assert f"gui-dist/{asset}{suffix}\n" in WINDOWS.split("path: |", 1)[1]


def test_macos_matrix_matches_updater_and_keeps_distinct_uploads():
    assert "runs-on: ${{ matrix.runner }}" in MACOS
    assert 'test "$(uname -m)" = "${{ matrix.arch }}"' in MACOS
    assert "name: selftest-macos-${{ matrix.arch }}" in MACOS
    assert "name: ${{ matrix.artifact }}" in MACOS
    assert 'build-ipatool.sh "${{ matrix.ipatool_asset }}"' in MACOS
    assert "ipatool-2.8.1-${{ matrix.ipatool_asset }}.tar.gz" in MACOS
    uploads = MACOS.split("name: ${{ matrix.artifact }}", 1)[1]
    for runner, arch, helper in (
        ("macos-latest", "arm64", "macos-arm64"),
        ("macos-15-intel", "x86_64", "macos-amd64"),
    ):
        asset = asset_name_for("darwin", arch)
        artifact = asset.removesuffix(".zip")
        assert (
            f"- runner: {runner}\n"
            f"            arch: {arch}\n"
            f"            ipatool_asset: {helper}\n"
            f"            artifact: {artifact}\n"
        ) in MACOS
        rendered = uploads.replace("${{ matrix.artifact }}", artifact)
        for suffix in ("", ".sha256"):
            assert f"gui-dist/{asset}{suffix}\n" in rendered


def test_intel_build_pins_native_wheel_before_installing_locked_runtime():
    before, after = MACOS.split("python packaging/intel_crypto.py build")
    assert before.count("if: matrix.arch == 'x86_64'") == 2
    assert 'python-version: "3.11"' in before
    assert 'python-version: "3.12"' not in before
    assert after.index('python-version: "3.12"') < after.index(
        "--find-links requirements/wheels -r requirements/runtime.lock"
    )
