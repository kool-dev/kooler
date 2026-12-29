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
    page.click("#keys")
    page.fill("#key-name", "viewer")
    page.fill("#key-scope", "console-test")
    page.click("#save-key")
    expect(page.locator("#issued-secret")).to_be_visible()
    secret = page.input_value("#issued-secret")
    assert len(secret) == 64
    page.click("#saved")
    assert not page.input_value("#issued-secret")
    page.click("#done")
    s3.create_bucket(Bucket="unrelated")
    viewer = browser.new_page()
    viewer.goto(url + "/.kooler/")
    viewer.fill("#access", "viewer")
    viewer.fill("#secret", secret)
    viewer.click("#login button")
    expect(viewer.locator("tbody")).not_to_contain_text("unrelated")
    viewer.get_by_text("console-test", exact=True).click()
    expect(viewer.locator("#keys")).to_be_hidden()
    expect(viewer.locator("#upload")).to_be_hidden()
    page.click("#keys")
    page.get_by_text("Edit", exact=True).click()
    page.select_option("#key-mode", "write")
    page.click("#save-key")
    expect(page.locator("#key-list")).to_contain_text("Read & write")
    viewer.click("#refresh")
    expect(viewer.locator("#upload")).to_be_visible()
    page.get_by_text("Revoke", exact=True).click()
    expect(page.locator("#key-list")).to_be_empty()
    viewer.click("#refresh")
    expect(viewer.locator("output")).to_contain_text("SignatureDoesNotMatch")
    page.click("#done")
    page.click("#logout")
    expect(page.locator("#login")).to_be_visible()
    browser.close()
print("Browser console passed")
