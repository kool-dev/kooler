import shutil
import tempfile

from playwright.sync_api import expect, sync_playwright
from s3 import server

with (
    tempfile.TemporaryDirectory() as data,
    server(data) as (s3, url),
    sync_playwright() as pw,
):
    browser = pw.chromium.launch(
        executable_path=shutil.which("chromium"), headless=True
    )
    page = browser.new_page()
    page.on("pageerror", lambda e: print(e))
    page.goto(url + "/.kooler/")
    page.fill("#access", "local")
    page.fill("#secret", "test-secret")
    page.click("#login button")
    expect(page.locator("#workspace")).to_be_visible()
    page.click("#create")
    page.fill("#bucket", "console-test")
    page.click("#new .primary")
    page.get_by_text("console-test", exact=True).click()
    expect(page.locator("#upload")).to_be_visible()
    page.set_input_files(
        "#file", {"name": "A + b.txt", "mimeType": "text/plain", "buffer": b"test"}
    )
    expect(page.locator("tbody")).to_contain_text("A + b.txt")
    assert (
        s3.get_object(Bucket="console-test", Key="A + b.txt")["Body"].read() == b"test"
    )
    with page.expect_download() as download:
        page.get_by_text("Download").click()
    assert download.value.path().read_bytes() == b"test"
    page.on("dialog", lambda dialog: dialog.accept())
    page.locator(".delete").click()
    expect(page.locator("#empty")).to_be_visible()
    page.click("#logout")
    expect(page.locator("#login")).to_be_visible()
    browser.close()
print("Browser console passed")
