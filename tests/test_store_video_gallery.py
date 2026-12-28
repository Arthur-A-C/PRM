"""MP4 gallery video support for Choice store (wc_productdata_options._product_video). Mocks only."""
import io
import json
import re
import zipfile
from copy import deepcopy

import httpx
import pytest
from registration_identity_fixture import mocked_registration_identity  # noqa: F401

from app.services import store_registration_authorization as authorization
from app.services.store_config import StoreSettings
from app.services.store_publish import PublishSettings, file_info
from app.services.store_registration_jobs import Jobs, process_one
from app.services.store_registration_plan import DEFAULT_PRODUCTDATA_OPTION, VIDEO_META_KEY, normalize_scope

pytestmark = pytest.mark.usefixtures("mocked_registration_identity")

SKU = "121001000001"
MP4_BYTES = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + b"\x00" * 64
MP4_BYTES_2 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x01" * 64
VIDEO_ONLY = {"gallery": False, "documents": False, "main": False, "video": True}


@pytest.fixture
def settings():
    return StoreSettings(
        _env_file=None,
        CHOICE_WC_URL="https://staging.example.test",
        CHOICE_WC_KEY="ck_test",
        CHOICE_WC_SECRET="cs_test",
        CHOICE_WP_USER="user",
        CHOICE_WP_APP_PASSWORD="app_password",
        SAG_WC_URL="https://sag.example.test",
        SAG_WC_KEY="ck_sag",
        SAG_WC_SECRET="cs_sag",
        SAG_WP_USER="user_sag",
        SAG_WP_APP_PASSWORD="app_password_sag",
        PRM_STORE_ORGANIZATION_ID="org",
    )


@pytest.fixture
def jobs(tmp_path):
    policy = PublishSettings(
        _env_file=None,
        enabled=True,
        staging_origin="https://staging.example.test",
        staging_sku=SKU,
        storage_dir=str(tmp_path / "queue"),
    )
    return Jobs(policy)


def zip_videos(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in entries:
            z.writestr(name, data)
    return buf.getvalue()


class VideoStore:
    def __init__(self, *, sku=SKU, video_meta=True, existing_video="", extra_meta=None, images=None, wcda=None):
        meta = []
        if wcda is not None:
            meta.append({"id": 50, "key": "_wcda_arquivos", "value": deepcopy(wcda)})
        if video_meta:
            opt = deepcopy(DEFAULT_PRODUCTDATA_OPTION)
            opt["_bubble_new"] = '"yes"'
            opt["_custom_tab_title"] = "Guia"
            opt["_product_video"] = existing_video
            meta.append({"id": 77, "key": VIDEO_META_KEY, "value": [opt]})
        if extra_meta:
            meta.extend(deepcopy(extra_meta))
        self.product = {
            "id": 42,
            "sku": sku,
            "name": "Alicate Decapador 20050",
            "description": "Untouched",
            "regular_price": "199.90",
            "images": [{"id": i, "src": f"https://staging.example.test/old-{i}.png"} for i in (images or [10])],
            "meta_data": meta,
        }
        self.library = {10: "https://staging.example.test/old-10.png"}
        self.next_id = 100
        self.posts = 0
        self.uploaded_mimes = []
        self.puts = []
        self.methods = []

    def handle(self, request):
        self.methods.append(request.method)
        if request.method == "OPTIONS":
            allow = "GET, POST" if "/wp/v2/media" in request.url.path else "GET, POST, PUT"
            return httpx.Response(200, headers={"Allow": allow})
        if request.method == "GET":
            if request.url.path.endswith("/users/me"):
                return httpx.Response(200, json={
                    "id": 7,
                    "capabilities": {
                        "upload_files": True,
                        "edit_products": True,
                        "edit_published_products": True,
                        "edit_others_products": True,
                    },
                })
            if "/wp/v2/media" in request.url.path:
                q = request.url.params.get("search", "")
                rows = [{"id": mid, "source_url": url} for mid, url in self.library.items() if q and q in url]
                return httpx.Response(200, json=rows)
            if request.url.path.endswith("/products"):
                return httpx.Response(200, json=[deepcopy(self.product)])
            return httpx.Response(200, json=deepcopy(self.product))
        if request.method == "POST" and "/wp/v2/media" in request.url.path:
            self.posts += 1
            raw = request.content
            name = re.search(rb'filename="([^"]+)"', raw)[1].decode()
            ctype = re.search(rb'Content-Type:\s*([^\r\n]+)', raw)
            self.uploaded_mimes.append(ctype[1].decode().strip() if ctype else "")
            mid = self.next_id
            self.next_id += 1
            url = f"https://staging.example.test/wp-content/uploads/2026/12/{name}"
            self.library[mid] = url
            return httpx.Response(201, json={"id": mid, "source_url": url})
        if request.method == "PUT":
            payload = json.loads(request.content)
            self.puts.append(deepcopy(payload))
            if "images" in payload:
                self.product["images"] = [{"id": i["id"], "src": self.library[i["id"]]} for i in payload["images"]]
            if "meta_data" in payload:
                for entry in payload["meta_data"]:
                    key = entry["key"]
                    existing = next((m for m in self.product["meta_data"] if m["key"] == key), None)
                    if existing:
                        existing["value"] = deepcopy(entry["value"])
                    else:
                        new_id = 90 + len(self.product["meta_data"])
                        self.product["meta_data"].append({"id": new_id, "key": key, "value": deepcopy(entry["value"])})
            return httpx.Response(200, json=deepcopy(self.product))
        pytest.fail(f"Unexpected request: {request.method} {request.url}")


def drain(jobs, settings, store):
    while process_one(jobs, settings, httpx.MockTransport(store.handle)):
        pass


def get_item(jobs, identifier, sku=SKU):
    return next(i for i in jobs.detail(identifier, "org", "owner")["items"] if i["sku"] == sku)


def test_file_info_validates_mp4_signature(tmp_path):
    good = tmp_path / "demo.mp4"
    good.write_bytes(MP4_BYTES)
    info = file_info(good)
    assert info["mime"] == "video/mp4" and info["bytes"] == len(MP4_BYTES)

    bad = tmp_path / "fake.mp4"
    bad.write_bytes(b"NOT A VIDEO AT ALL 12345")
    with pytest.raises(ValueError, match="MP4 inválido"):
        file_info(bad)


def test_normalize_scope_preserves_legacy_three_keys_and_supports_video():
    assert normalize_scope("gallery,documents") == {"gallery": True, "documents": True, "main": False}
    assert normalize_scope({"gallery": True, "documents": False, "main": False}) == {
        "gallery": True, "documents": False, "main": False,
    }
    assert normalize_scope("video") == {"gallery": False, "documents": False, "main": False, "video": True}
    assert normalize_scope("all") == {"gallery": True, "documents": True, "main": True, "video": True}
    with pytest.raises(ValueError):
        normalize_scope({"gallery": False, "documents": False, "main": False, "video": False})


def test_video_only_creates_absent_wc_productdata_options_and_is_idempotent(jobs, settings):
    store = VideoStore(video_meta=False, images=[10], wcda=[])
    raw = zip_videos([(f"{SKU}/20050 - Produto.mp4", MP4_BYTES)])
    identifier = jobs.create("choice", "org", "owner", None, raw, settings,
                             identification="folder", archive_name="Videos_Jokari_CIGAM.zip", scope=VIDEO_ONLY)
    drain(jobs, settings, store)
    item = get_item(jobs, identifier)
    assert item["state"] == "review", item["error"]
    assert item["dry_run"]["video"]["mode"] == "absent"
    assert item["dry_run"]["video"]["actions"][0]["action"] == "upload"
    assert store.posts == 0 and not store.puts

    jobs.approve(identifier, "org", "owner", [SKU])
    jobs.confirm(identifier, "org", "owner", settings, [SKU], confirmed=True)
    drain(jobs, settings, store)
    done = get_item(jobs, identifier)
    assert done["state"] == "done", done["error"]
    assert done["result"]["video_updated"] is True
    assert store.uploaded_mimes == ["video/mp4"]
    assert [set(p) for p in store.puts] == [{"meta_data"}]
    vmeta = next(m for m in store.product["meta_data"] if m["key"] == VIDEO_META_KEY)
    assert vmeta["value"][0]["_product_video"].endswith(".mp4")
    assert vmeta["value"][0]["_product_video_placement"] == ""
    assert store.product["images"][0]["id"] == 10
    assert store.product["regular_price"] == "199.90"

    # Second batch with identical bytes detects hash identity: nothing to send.
    second = jobs.create("choice", "org", "owner", None, raw, settings,
                         identification="folder", archive_name="Videos_Jokari_CIGAM.zip", scope=VIDEO_ONLY)
    drain(jobs, settings, store)
    item2 = get_item(jobs, second)
    assert item2["state"] == "nothing", item2["error"]
    assert item2["dry_run"]["video"]["actions"][0]["action"] == "already_linked"
    assert store.posts == 1 and len(store.puts) == 1


def test_video_update_preserves_existing_flatsome_fields_and_supports_rollback(jobs, settings):
    old_yt = "https://www.youtube.com/watch?v=vmB0gW3hwbQ"
    store = VideoStore(video_meta=True, existing_video=old_yt, images=[10], wcda=[])
    raw = zip_videos([(f"{SKU}/20050 - Produto.mp4", MP4_BYTES)])
    identifier = jobs.create("choice", "org", "owner", None, raw, settings,
                             identification="folder", archive_name="Videos_Jokari_CIGAM.zip", scope=VIDEO_ONLY)
    drain(jobs, settings, store)
    item = get_item(jobs, identifier)
    assert item["state"] == "review"
    assert item["dry_run"]["video"]["mode"] == "replace"
    assert item["dry_run"]["video"]["actions"][0]["action"] == "replace"
    assert item["dry_run"]["video"]["current_url"] == old_yt

    jobs.approve(identifier, "org", "owner", [SKU])
    jobs.confirm(identifier, "org", "owner", settings, [SKU], confirmed=True)
    drain(jobs, settings, store)
    done = get_item(jobs, identifier)
    assert done["state"] == "done", done["error"]
    vmeta = next(m for m in store.product["meta_data"] if m["key"] == VIDEO_META_KEY)
    assert vmeta["value"][0]["_bubble_new"] == '"yes"'
    assert vmeta["value"][0]["_custom_tab_title"] == "Guia"
    assert vmeta["value"][0]["_product_video"].endswith(".mp4")

    # Rollback restores exact previous YouTube URL and preserves media in library (no DELETE).
    jobs.request_rollback(identifier, "org", "owner", [SKU], confirmed=True)
    drain(jobs, settings, store)
    rb = get_item(jobs, identifier)
    assert rb["state"] == "rolled_back", rb["error"]
    vmeta_after = next(m for m in store.product["meta_data"] if m["key"] == VIDEO_META_KEY)
    assert vmeta_after["value"][0]["_product_video"] == old_yt
    assert vmeta_after["value"][0]["_bubble_new"] == '"yes"'
    assert vmeta_after["value"][0]["_custom_tab_title"] == "Guia"
    assert "DELETE" not in store.methods


def test_video_blocks_multiple_mp4_and_non_choice_store(jobs, settings):
    raw_multi = zip_videos([
        (f"{SKU}/a.mp4", MP4_BYTES),
        (f"{SKU}/b.mp4", MP4_BYTES_2),
    ])
    store = VideoStore(video_meta=True)
    bid = jobs.create("choice", "org", "owner", None, raw_multi, settings,
                      identification="folder", archive_name="multi.zip", scope=VIDEO_ONLY)
    drain(jobs, settings, store)
    item = get_item(jobs, bid)
    assert item["state"] == "blocked"
    assert "apenas 1 vídeo" in item["error"]

    raw_one = zip_videos([(f"{SKU}/demo.mp4", MP4_BYTES)])
    bid_sag = jobs.create("sag", "org", "owner", None, raw_one, settings,
                          identification="folder", archive_name="sag.zip", scope=VIDEO_ONLY)
    drain(jobs, settings, store)
    item_sag = get_item(jobs, bid_sag)
    assert item_sag["state"] == "blocked"
    assert "Choice" in item_sag["error"]


def test_worker_rejects_resealed_plan_with_video_outside_scope(jobs, settings):
    import hashlib
    store = VideoStore(video_meta=True)
    raw = zip_videos([(f"{SKU}/demo.mp4", MP4_BYTES)])
    bid = jobs.create("choice", "org", "owner", None, raw, settings,
                      identification="folder", archive_name="demo.zip", scope=VIDEO_ONLY)
    drain(jobs, settings, store)
    jobs.approve(bid, "org", "owner", [SKU])
    jobs.confirm(bid, "org", "owner", settings, [SKU], confirmed=True)
    with jobs.db() as db:
        plan = json.loads(db.execute("SELECT plan FROM jobs WHERE batch=?", (bid,)).fetchone()[0])
    # Tamper scope to video=False and reseal hash/binding: check_scope must still refuse.
    plan["input"]["scope"]["video"] = False
    plan["dry_run"]["registration_scope"]["video"] = False
    record = {"org": "org", "company": "choice", "origin": "https://staging.example.test"}
    authorization.seal(record, SKU, plan)
    plan["approval"]["dry_run_sha256"] = plan["dry_run"]["dry_run_sha256"]
    plan["execution"]["dry_run_sha256"] = plan["dry_run"]["dry_run_sha256"]
    plan["execution"]["approval"] = plan["approval"]
    with jobs.db() as db:
        db.execute("UPDATE jobs SET plan=? WHERE batch=?", (json.dumps(plan), bid))
    drain(jobs, settings, store)
    item = get_item(jobs, bid)
    assert item["state"] == "error" and "escopo" in item["error"].lower()
    assert store.posts == 0 and not store.puts


def test_combined_gallery_documents_and_video_in_single_put(jobs, settings):
    import io as _io
    from PIL import Image
    img_buf = _io.BytesIO()
    Image.new("RGB", (20, 20), "blue").save(img_buf, "PNG")
    raw = zip_videos([
        (f"{SKU}/{SKU}_2.png", img_buf.getvalue()),
        (f"{SKU}/{SKU}_Datasheet.pdf", b"%PDF-1.4 demo"),
        (f"{SKU}/20050 - Produto.mp4", MP4_BYTES),
    ])
    store = VideoStore(video_meta=True, images=[10], wcda=[])
    scope = {"gallery": True, "documents": True, "main": False, "video": True}
    bid = jobs.create("choice", "org", "owner", None, raw, settings,
                      identification="folder", archive_name="combo.zip", scope=scope)
    drain(jobs, settings, store)
    item = get_item(jobs, bid)
    assert item["state"] == "review", item["error"]
    jobs.approve(bid, "org", "owner", [SKU])
    jobs.confirm(bid, "org", "owner", settings, [SKU], confirmed=True)
    drain(jobs, settings, store)
    done = get_item(jobs, bid)
    assert done["state"] == "done", done["error"]
    assert len(store.puts) == 1
    put = store.puts[0]
    assert set(put.keys()) == {"images", "meta_data"}
    assert {m["key"] for m in put["meta_data"]} == {"_wcda_arquivos", VIDEO_META_KEY}
    assert len(store.product["images"]) == 2
    assert store.product["images"][0]["id"] == 10
    assert done["result"]["documents_added"] == 1
    assert done["result"]["video_updated"] is True
