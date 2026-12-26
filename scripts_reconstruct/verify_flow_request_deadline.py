"""Exercise real Flow pool contention/cancellation without opening any browser.

Uses this installation's existing account/profile paths and an original stored
scene prompt. Real profile locks stay held while production methods run, so no
browser, authentication, generation, or provider request can begin.
"""
import asyncio
import concurrent.futures
import hashlib
import json
import logging
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services import flow_service


def stopped_before_profile_side_effects(profile, account, prompt, image):
    from app.services.flow_browser import (FlowBrowser, FlowRequestBudget,
                                            FlowRequestCancelled, FlowRequestTimeout)

    active = [False]
    side_effects = []

    def observe(event, args):
        if active[0] and event in {"os.mkdir", "os.remove", "os.rmdir", "subprocess.Popen"}:
            side_effects.append(event)
            raise AssertionError("Stopped request attempted " + event)

    sys.addaudithook(observe)
    for cancel in (True, False):
        budget = FlowRequestBudget(timeout=1 if cancel else 0)
        if cancel:
            budget.cancel_event.set()
        browser = FlowBrowser(Path(profile), request_budget=budget)
        active[0] = True
        try:
            operations = (
                lambda: browser.start(),
                lambda: browser.open_project(account["projectId"]),
                lambda: browser.generate_image(prompt, account["projectId"]),
                lambda: browser.download(image.as_uri()),
                lambda: flow_service._FlowBrowserPool().acquire(profile, request_budget=budget),
            )
            for operation in operations:
                try:
                    operation()
                except (FlowRequestCancelled, FlowRequestTimeout):
                    pass
                else:
                    raise AssertionError("Stopped original operation proceeded")
        finally:
            active[0] = False
        assert browser._proc is None and browser._cdp is None and not side_effects
    print("ORIGINAL_START_PROJECT_GENERATION_DOWNLOAD_GUARDS_OK cancelled_and_expired=True no_profile_side_effects=True")


def bounded_original_pool(profile):
    pool = flow_service._FlowBrowserPool()
    held = pool._lock_for(str(Path(profile)).lower())
    held.acquire()
    errors = []

    def acquire_contended():
        try:
            pool.acquire(profile, timeout=.15)
        except Exception as error:
            errors.append(error)

    worker = threading.Thread(target=acquire_contended, daemon=True)
    started = time.monotonic()
    worker.start()
    worker.join(.8)
    # On the original bug, leave the lock held until process exit. Releasing it
    # would allow the broken worker to start a browser, which is forbidden here.
    if worker.is_alive():
        print("FAIL ORIGINAL_POOL_ACQUIRE_IGNORES_TIMEOUT worker_still_waiting=True browser_started=False")
        raise SystemExit(1)
    held.release()
    elapsed = time.monotonic() - started
    assert errors and "FLOW_DEADLINE" in str(errors[0]), errors
    assert not pool._sessions
    print(f"ORIGINAL_POOL_LOCK_TIMEOUT_OK elapsed={elapsed:.3f}s browser_started=False")


async def cancelled_original_pipeline(accounts, config, prompt):
    from app.services.flow_browser import FlowRequestBudget

    locks = []
    for account in accounts:
        profile = flow_service._resolve_account_profile_dir(account)
        assert profile and Path(profile).is_dir()
        lock = flow_service._FLOW_BROWSER_POOL._lock_for(str(Path(profile)).lower())
        if lock not in locks:
            assert lock.acquire(blocking=False)
            locks.append(lock)
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="inew-real-flow-check")
    loop = asyncio.get_running_loop()
    loop.set_default_executor(executor)
    try:
        try:
            await flow_service.generate_flow_image(prompt, model=config["model"], strict=True, timeout=0)
        except Exception as error:
            assert "FLOW_DEADLINE phase=queued" in str(error), str(error)
        else:
            raise AssertionError("Expired original pipeline proceeded")
        account = accounts[0]
        budget = FlowRequestBudget(timeout=.9)
        task = asyncio.create_task(flow_service._generate_flow_image_browser(
            prompt, aspect="9:16", model=config["model"], project_id=account["projectId"],
            profile_dir=flow_service._resolve_account_profile_dir(account), strict=True,
            request_budget=budget))
        await asyncio.sleep(.05)
        started = time.monotonic()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("Original browser coroutine ignored cancellation")
        # A real event queued behind the production worker on the sole executor
        # thread proves that worker exited while the profile lock remained held.
        finished = threading.Event()
        await asyncio.wait_for(loop.run_in_executor(None, finished.set), timeout=1.5)
        elapsed = time.monotonic() - started
        assert finished.is_set() and elapsed < .6, elapsed
        assert budget.cancel_event.is_set()
        assert not flow_service._FLOW_BROWSER_POOL._sessions
        print(f"ORIGINAL_BROWSER_WORKER_CANCELLED_BEFORE_START elapsed={elapsed:.3f}s no_paid_rpc=True")

        task = asyncio.create_task(flow_service.generate_flow_image(
            prompt, aspect="9:16", model=config["model"], strict=True, timeout=.9))
        await asyncio.sleep(.05)
        started = time.monotonic()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("Original Flow pipeline ignored cancellation")
        finished = threading.Event()
        await asyncio.wait_for(loop.run_in_executor(None, finished.set), timeout=1.5)
        elapsed = time.monotonic() - started
        assert finished.is_set() and elapsed < .6, elapsed
        assert not flow_service._FLOW_BROWSER_POOL._sessions
        print(f"ORIGINAL_FLOW_PIPELINE_CANCELLED_NO_ACCOUNT_RETRY elapsed={elapsed:.3f}s no_browser=True no_network=True")

        started = time.monotonic()
        try:
            await flow_service.generate_flow_image(prompt, aspect="9:16", model=config["model"],
                                                    strict=True, timeout=.15)
        except Exception as error:
            assert "FLOW_DEADLINE phase=profile_lock" in str(error), str(error)
        else:
            raise AssertionError("Original Flow pipeline ignored shared deadline")
        finished = threading.Event()
        await asyncio.wait_for(loop.run_in_executor(None, finished.set), timeout=1.5)
        elapsed = time.monotonic()-started
        assert elapsed < .7 and not flow_service._FLOW_BROWSER_POOL._sessions
        print(f"ORIGINAL_FLOW_SHARED_DEADLINE_PHASE_OK elapsed={elapsed:.3f}s phase=profile_lock no_browser=True")
    finally:
        for lock in locks:
            lock.release()


def main():
    paths = [flow_service.FLOW_ACCOUNTS_FILE, flow_service.FLOW_CONFIG_FILE]
    assert all(path.is_file() for path in paths)
    original = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    config = flow_service.get_flow_config()
    accounts = [account for account in flow_service.get_flow_accounts()
                if account.get("enabled", True) and account.get("useImage", True)]
    assert config["engine"] == "flow" and accounts
    profile = flow_service._resolve_account_profile_dir(accounts[0])
    assert Path(profile).is_dir()
    prepared = json.loads((ROOT / "data/outputs/one_click/5151aa1138a84e52b9a0f762779fbf15/05-studio.json").read_text(encoding="utf-8"))
    prompt = prepared["scenes"][0]["ai_prompt"]
    assert prompt
    bounded_original_pool(profile)
    stopped_before_profile_side_effects(profile, accounts[0], prompt,
                                        Path(prepared["timeline_images"][0]["path"]).resolve())
    asyncio.run(cancelled_original_pipeline(accounts, config, prompt))
    assert original == {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    print(f"REAL_FLOW_SETTINGS_UNCHANGED=True enabled_image_accounts={len(accounts)} model={config['model']}")
    print("FLOW_LOCK_AND_CANCELLATION_COMPONENT_CHECKS_PASSED NO_END_TO_END_GENERATION_CLAIM=True")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    main()
