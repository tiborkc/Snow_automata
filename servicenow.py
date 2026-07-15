import time
import threading
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import Manager

from pymongo import MongoClient
from playwright.sync_api import sync_playwright

import config

TARGET_ORDER_ID = "260715-E00000003"
MAX_WORKERS = 5


def get_collection():
    client = MongoClient(
        config.MONGO_URI,
        serverSelectionTimeoutMS=5000,
    )
    client.admin.command("ping")
    db = client["ictsoml"]
    return db["service-order"]


def wait_for_completed(external_id, stop_event, timeout_sec=None, poll_interval=5):
    try:
        collection = get_collection()
        start = time.time()
        last_state = None

        while not stop_event.is_set():
            doc = collection.find_one(
                {"externalId": external_id},
                {"state": 1, "_id": 0},
            )

            if doc:
                state = doc.get("state")
                if state != last_state:
                    print(f"[SOM] {external_id} state = {state}")
                    last_state = state

                if state in {"COMPLETED", "FAILED", "HELD"}:
                    stop_event.set()
                    return True
            else:
                if last_state != "NOT_FOUND":
                    print(f"[SOM] {external_id} not found yet")
                    last_state = "NOT_FOUND"

            if timeout_sec is not None and time.time() - start > timeout_sec:
                stop_event.set()
                raise TimeoutError("SOM timeout")

            time.sleep(poll_interval)

    except Exception as e:
        print(f"[SOM ERROR] {e}")
        stop_event.set()


def build_order_list_url(order_id: str) -> str:
    return f"{config.SERVICE_NOW_URL}/wm_order_list.do?sysparm_query=state%3D18%5Eu_order_idSTARTSWITH{order_id}&sysparm_first_row=1&sysparm_view="


def wait_for_full_load(page, timeout=15000):
    try:
        page.wait_for_load_state("load", timeout=timeout)
        page.wait_for_load_state("networkidle", timeout=timeout)
    except Exception:
        pass


def click_button_and_save(page, selector):
    btn = page.locator(selector).first
    if btn.count() > 0 and btn.is_visible():
        try:
            btn.click(force=True)
            page.wait_for_timeout(500)

            save_btn = page.locator("#sysverb_update_and_stay").first
            if save_btn.count() > 0:
                save_btn.click(force=True)
                wait_for_full_load(page)
                page.wait_for_timeout(1500)
                return True
        except Exception as e:
            print(f"[CLICK/SAVE ERROR] Selector: {selector} - {e}")
    return False


def fill_resolution_fields_via_js(page):
    try:
        page.evaluate(
            "let dt = document.getElementById('wm_task.u_resolved_time'); if(dt) dt.value = new Date().toISOString().slice(0, 19).replace('T', ' ');"
        )
        page.evaluate(f"""
            let s_by = document.getElementById('wm_task.u_solved_by');
            let resp = document.getElementById('wm_task.u_responsibility');
            let code = document.getElementById('wm_task.u_resolution_code');
            let notes = document.getElementById('wm_task.close_notes');
            
            if(s_by) {{ s_by.value = "{config.SOLVED_BY_VALUE}"; if(typeof onChange === 'function') onChange('wm_task.u_solved_by'); }}
            if(resp) {{ resp.value = "{config.RESPONSIBILITY_VALUE}"; if(typeof onChange === 'function') onChange('wm_task.u_responsibility'); }}
            if(code) {{ code.value = "{config.RESOLUTION_CODE_VALUE}"; if(typeof onChange === 'function') onChange('wm_task.u_resolution_code'); }}
            if(notes) {{ notes.value = "{config.RESOLUTION_NOTES}"; if(typeof onChange === 'function') onChange('wm_task.close_notes'); }}
        """)
    except Exception as e:
        print(f"[JS FILL ERROR] {e}")


def process_single_task(page, task_href):
    try:
        page.goto(f"{config.SERVICE_NOW_URL}/{task_href.lstrip('/')}")
        wait_for_full_load(page)
        page.wait_for_timeout(2000)

        while True:
            btn_accepted = page.locator("#tsm_set_accepted").first
            btn_assigned = page.locator("#tsm_set_assigned").first
            btn_active = page.locator("#tsm_set_active").first
            btn_resolved = page.locator("#tsm_set_resolved").first
            btn_closed = page.locator("#tsm_set_closed").first

            any_button_visible = False
            for b in [btn_accepted, btn_assigned, btn_active, btn_resolved, btn_closed]:
                if b.count() > 0 and b.is_visible():
                    any_button_visible = True
                    break

            if not any_button_visible:
                page.wait_for_timeout(2000)

                btn_accepted = page.locator("#tsm_set_accepted").first
                btn_assigned = page.locator("#tsm_set_assigned").first
                btn_active = page.locator("#tsm_set_active").first
                btn_resolved = page.locator("#tsm_set_resolved").first
                btn_closed = page.locator("#tsm_set_closed").first

                still_no_button = True
                for b in [
                    btn_accepted,
                    btn_assigned,
                    btn_active,
                    btn_resolved,
                    btn_closed,
                ]:
                    if b.count() > 0 and b.is_visible():
                        still_no_button = False
                        break

                if still_no_button:
                    return
                else:
                    continue

            if btn_accepted.count() > 0 and btn_accepted.is_visible():
                click_button_and_save(page, "#tsm_set_accepted")
                continue

            if btn_assigned.count() > 0 and btn_assigned.is_visible():
                click_button_and_save(page, "#tsm_set_assigned")
                continue

            if btn_active.count() > 0 and btn_active.is_visible():
                click_button_and_save(page, "#tsm_set_active")
                continue

            if btn_resolved.count() > 0 and btn_resolved.is_visible():
                btn_resolved.click(force=True)
                page.wait_for_timeout(500)
                fill_resolution_fields_via_js(page)

                save_btn = page.locator("#sysverb_update_and_stay").first
                if save_btn.count() > 0:
                    save_btn.click(force=True)
                    wait_for_full_load(page)
                    page.wait_for_timeout(1500)
                continue

            if btn_closed.count() > 0 and btn_closed.is_visible():
                click_button_and_save(page, "#tsm_set_closed")
                continue

            page.wait_for_timeout(1000)

    except Exception as e:
        print(f"[TASK CRITICAL ERROR] {e}")
        raise e


def process_tasks(page):
    try:
        container = page.locator("div#wm_order\\.wm_task\\.parent")
        container.wait_for(state="visible", timeout=15000)

        rows = container.locator("tr.list_row")
        row_count = rows.count()

        task_hrefs = []
        for i in range(row_count):
            row = rows.nth(i)
            link = row.locator("td.vt a.linked.formlink")

            if link.count() == 0:
                continue

            task_text = link.first.inner_text().strip()
            flag = row.locator("td").nth(4).inner_text().strip()

            if task_text.startswith("WOT") and flag.lower() == "true":
                href = link.first.get_attribute("href")
                if href:
                    task_hrefs.append(href)

        for href in task_hrefs:
            try:
                process_single_task(page, href)
                page.go_back()
                wait_for_full_load(page)
                page.wait_for_timeout(2000)
            except Exception:
                print("[TASKS ERROR] Megszakítás elakadás miatt.")
                break

    except Exception as e:
        print(f"[TASKS ERROR] {e}")


def worker_process_job(order_href, worker_id, processed_list):
    browser = None
    context = None
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                storage_state="servicenow_auth.json",
                ignore_https_errors=True,
                viewport={"width": 1920, "height": 1080},
            )
            page = context.new_page()

            page.goto(f"{config.SERVICE_NOW_URL}/{order_href.lstrip('/')}")
            wait_for_full_load(page)

            process_tasks(page)

            context.close()
            browser.close()

    except Exception as e:
        print(f"[WORKER-{worker_id} ERROR] {order_href} - {e}")
    finally:
        if order_href in processed_list:
            try:
                processed_list.remove(order_href)
            except Exception:
                pass

        try:
            if context:
                context.close()
            if browser:
                browser.close()
        except Exception:
            pass


def run_snow(stop_event: threading.Event, target_order_id: str):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        main_context = browser.new_context(
            storage_state="servicenow_auth.json",
            ignore_https_errors=True,
            viewport={"width": 1920, "height": 1080},
        )
        main_page = main_context.new_page()

        with Manager() as manager:
            processed_orders = manager.list()

            try:
                with ProcessPoolExecutor(max_workers=MAX_WORKERS) as executor:
                    while not stop_event.is_set():
                        try:
                            main_page.goto(build_order_list_url(target_order_id))
                            main_page.wait_for_load_state("load", timeout=10000)
                        except Exception as e:
                            print(
                                f"[MAIN NAVIGATION WARNING] Lista betöltése megszakadt: {e}. Újrapróbálkozás..."
                            )
                            time.sleep(2)
                            continue

                        rows = main_page.locator(
                            "table#wm_order_table tbody tr.list_row"
                        )
                        row_count = rows.count()

                        order_hrefs = []
                        for i in range(row_count):
                            row = rows.nth(i)
                            link = row.locator("td.vt a.linked.formlink").first

                            if link.count() > 0:
                                href = link.get_attribute("href")
                                if href:
                                    if href not in processed_orders:
                                        order_hrefs.append(href)

                        if order_hrefs:
                            futures = []
                            for idx, order_href in enumerate(order_hrefs):
                                if stop_event.is_set():
                                    break

                                processed_orders.append(order_href)
                                f = executor.submit(
                                    worker_process_job,
                                    order_href,
                                    idx + 1,
                                    processed_orders,
                                )
                                futures.append(f)

                            for f in futures:
                                try:
                                    f.result()
                                except Exception as fe:
                                    print(f"[MAIN ERROR] Hiba a processzben: {fe}")

                        time.sleep(5)

            finally:
                main_context.close()
                browser.close()


if __name__ == "__main__":
    stop_event = threading.Event()

    t1 = threading.Thread(
        target=run_snow,
        args=(stop_event, TARGET_ORDER_ID),
    )

    t2 = threading.Thread(
        target=wait_for_completed,
        args=(TARGET_ORDER_ID, stop_event),
    )

    t1.start()
    t2.start()

    t1.join()
    t2.join()
