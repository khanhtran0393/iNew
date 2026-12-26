"""Run browser configuration checks against a real isolated iNew instance."""
from pathlib import Path
import hashlib
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_publish_channels import PublishChannelTests

fixture = PublishChannelTests
try:
    fixture.setUpClass()
    checks = PublishChannelTests()
    target_id, _ = checks.create_accepted("douyin", target_id="", publish_mode="manual")
    post_id, video_id, _, video_file = checks.existing_video_for_post()
    draft_id, draft_video_id, _, _ = checks.existing_video_for_post("new")
    output = ROOT / "output" / "publish-channels-fix"
    output.mkdir(parents=True, exist_ok=True)
    environment = fixture.fixture.env.copy()
    environment.update({"INEW_TEST_BASE_URL": fixture.base_url, "INEW_TEST_USERNAME": fixture.username,
                        "INEW_TEST_PASSWORD": fixture.password, "INEW_TEST_OUTPUT": str(output),
                        "INEW_TEST_PUBLISH_TARGET_ID": str(target_id), "INEW_TEST_POST_ID": str(post_id),
                        "INEW_TEST_VIDEO_ID": str(video_id), "INEW_TEST_DRAFT_ID": str(draft_id),
                        "INEW_TEST_DRAFT_VIDEO_ID": str(draft_video_id)})
    node = shutil.which("node")
    if not node:
        raise RuntimeError("Node runtime unavailable")
    subprocess.run([node, str(ROOT / "scripts_reconstruct" / "verify_publish_channels.cjs")],
                   cwd=ROOT, env=environment, check=True, timeout=210)
    with zipfile.ZipFile(output / "browser-publishing-resources.zip") as archive:
        videos = [name for name in archive.namelist() if name.casefold().endswith(".mp4")]
        if len(videos) != 1:
            raise AssertionError("Browser download must contain exactly the selected video")
        selected_hash = hashlib.sha256(video_file.read_bytes()).hexdigest()
        if hashlib.sha256(archive.read(videos[0])).hexdigest() != selected_hash:
            raise AssertionError("Browser download video differs from the real selected MP4")
        if not any(name.casefold().endswith((".txt", ".json", ".md")) for name in archive.namelist()):
            raise AssertionError("Browser download omits accompanying publishing text")
        print("ACTUAL_BROWSER_ZIP_SELECTED_VIDEO_SHA256=" + selected_hash)
        print("ACTUAL_BROWSER_ZIP_VIDEO_AND_METADATA_VERIFIED")
finally:
    fixture.doClassCleanups()
