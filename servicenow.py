import time
import threading
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import Manager

from pymongo import MongoClient
from playwright.sync_api import sync_playwright

import config

TARGET_ORDER_ID = "261210-E00000004"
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


def has_error_banner(page):
    for sel in [
        "div.outputmsg_error",
        "div.output.notification-error",
        "span.outputmsg_text",
    ]:
        loc = page.locator(sel).first
        if loc.count() > 0 and loc.is_visible():
            try:
                return loc.inner_text().strip()
            except Exception:
                return "unknown error"
    return None


def save_and_verify(page, expected_gone_selector=None):
    save_btn = page.locator("#sysverb_update_and_stay").first
    if save_btn.count() == 0:
        return False
    try:
        save_btn.wait_for(state="visible", timeout=3000)
    except Exception:
        return False
    save_btn.click(force=True)
    wait_for_full_load(page)
    page.wait_for_timeout(1000)

    err = has_error_banner(page)
    if err:
        print(f"[SAVE ERROR] {err}")
        return False

    if expected_gone_selector:
        try:
            page.locator(expected_gone_selector).first.wait_for(
                state="hidden", timeout=5000
            )
        except Exception:
            pass

    return True


def wait_for_assigned_to(page, timeout=10000):
    try:
        page.locator(
            "#element\\.wm_task\\.assigned_to.is-filled"
        ).first.wait_for(state="visible", timeout=timeout)
        page.locator("#sys_display\\.wm_task\\.assigned_to").first.evaluate(
            """el => new Promise((resolve, reject) => {
                if (el.value && el.value.trim() !== '') return resolve();
                const obs = new MutationObserver(() => {
                    if (el.value && el.value.trim() !== '') { obs.disconnect(); resolve(); }
                });
                obs.observe(el, {attributes: true, childList: true});
                el.addEventListener('change', function handler() {
                    if (el.value && el.value.trim() !== '') { el.removeEventListener('change', handler); obs.disconnect(); resolve(); }
                });
                setTimeout(() => { obs.disconnect(); reject(new Error('timeout')); }, %d);
            })""" % timeout
        )
    except Exception:
        page.wait_for_timeout(2000)


def click_button_and_save(page, selector):
    btn = page.locator(selector).first
    if btn.count() > 0 and btn.is_visible():
        try:
            btn.click(force=True)
            page.wait_for_timeout(500)
            if selector == "#tsm_set_assigned":
                wait_for_assigned_to(page)
            return save_and_verify(page, expected_gone_selector=selector)
        except Exception as e:
            print(f"[CLICK/SAVE ERROR] Selector: {selector} - {e}")
    return False


def fill_resolution_fields_via_js(page):
    try:
        page.evaluate(
            "let dt = document.getElementById('wm_task.u_resolved_time'); if(dt) dt.value = new Date().toISOString().slice(0, 19).replace('T', ' ');"
        )
        page.evaluate(f"""
            (function() {{
                var fields = [
                    ['wm_task.u_solved_by',       '{config.SOLVED_BY_VALUE}'],
                    ['wm_task.u_responsibility',   '{config.RESPONSIBILITY_VALUE}'],
                    ['wm_task.u_resolution_code',  '{config.RESOLUTION_CODE_VALUE}'],
                    ['wm_task.close_notes',        '{config.RESOLUTION_NOTES}']
                ];
                for (var i = 0; i < fields.length; i++) {{
                    var name = fields[i][0];
                    var val  = fields[i][1];
                    if (typeof g_form !== 'undefined') {{
                        try {{ g_form.setValue(name, val); }} catch(e) {{}}
                    }} else {{
                        var el = document.getElementById(name);
                        if (el) {{
                            el.value = val;
                            el.dispatchEvent(new Event('change', {{bubbles: true}}));
                        }}
                    }}
                }}
            }})();
        """)
    except Exception as e:
        print(f"[JS FILL ERROR] {e}")


BUTTON_SELECTORS = [
    "#tsm_set_accepted",
    "#tsm_set_assigned",
    "#tsm_set_active",
    "#tsm_set_resolved",
    "#tsm_set_closed",
]
MAX_TRANSITIONS = 15
MAX_RETRIES_PER_STATE = 3


def _find_visible_button(page):
    for sel in BUTTON_SELECTORS:
        loc = page.locator(sel).first
        if loc.count() > 0 and loc.is_visible():
            return sel
    return None


def process_single_task(page, task_href):
    try:
        page.goto(f"{config.SERVICE_NOW_URL}/{task_href.lstrip('/')}")
        wait_for_full_load(page)
        page.wait_for_timeout(1500)

        transitions = 0
        retries = 0
        last_button = None

        while transitions < MAX_TRANSITIONS:
            current = _find_visible_button(page)

            if current is None:
                page.wait_for_timeout(2000)
                current = _find_visible_button(page)
                if current is None:
                    return

            if current == last_button:
                retries += 1
                if retries >= MAX_RETRIES_PER_STATE:
                    print(f"[TASK] Stuck on {current} after {retries} retries, skipping")
                    return
            else:
                retries = 0
                last_button = current

            if current == "#tsm_set_resolved":
                page.locator(current).first.click(force=True)
                page.wait_for_timeout(500)
                fill_resolution_fields_via_js(page)
                page.wait_for_timeout(300)
                if not save_and_verify(page, expected_gone_selector=current):
                    page.reload()
                    wait_for_full_load(page)
                    page.wait_for_timeout(1000)
                    continue
            else:
                if not click_button_and_save(page, current):
                    page.reload()
                    wait_for_full_load(page)
                    page.wait_for_timeout(1000)
                    continue

            transitions += 1

        if transitions >= MAX_TRANSITIONS:
            print(f"[TASK] Hit transition limit ({MAX_TRANSITIONS})")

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
