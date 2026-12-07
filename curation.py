import hashlib
import json
import mimetypes
import os
import secrets
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests
import truststore


FOUR_K_URL_KEY = "url-4K-SDR-240FPS"
MAX_PREVIEW_IMAGE_BYTES = 8 * 1024 * 1024
PREVIEW_IMAGE_CHUNK_SIZE = 64 * 1024
PREVIEW_CACHE_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
PREVIEW_CACHE_MAGIC = b"AERIAL-DOWNLOADER-PREVIEW-V1\n"


def data_directory():
    home = Path.home()
    sudo_user = os.environ.get("SUDO_USER")
    if os.geteuid() == 0 and sudo_user:
        import pwd

        home = Path(pwd.getpwnam(sudo_user).pw_dir)
    return home / "Library" / "Application Support" / "aerials-downloader"


def selection_path():
    return data_directory() / "selection.json"


def library_directory():
    return data_directory() / "library"


def selection_state_path():
    return data_directory() / "sync-state.json"


def _display_name(value, prefix):
    return value.replace(prefix, "") if isinstance(value, str) else ""


def _preview_cache_path(url):
    extension = Path(urlparse(url).path).suffix.lower()
    if extension not in {".jpg", ".jpeg", ".png", ".webp"}:
        extension = ".img"
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return data_directory() / "previews" / f"{digest}{extension}"


def _read_cached_preview_image(cache_path):
    with cache_path.open("rb") as file:
        if file.read(len(PREVIEW_CACHE_MAGIC)) == PREVIEW_CACHE_MAGIC:
            content_type_line = file.readline(1024)
            if not content_type_line.endswith(b"\n"):
                raise ValueError(f"Invalid cached preview metadata: {cache_path}")
            try:
                content_type = json.loads(content_type_line)
            except json.JSONDecodeError as error:
                raise ValueError(
                    f"Invalid cached preview metadata: {cache_path}"
                ) from error
            if not isinstance(content_type, str) or not content_type.startswith(
                "image/"
            ):
                raise ValueError(f"Invalid cached preview metadata: {cache_path}")
        else:
            file.seek(0)
            content_type = mimetypes.guess_type(cache_path.name)[0]

        content = file.read(MAX_PREVIEW_IMAGE_BYTES + 1)

    if len(content) > MAX_PREVIEW_IMAGE_BYTES:
        raise ValueError(f"Cached preview image is too large: {cache_path}")
    if content_type is None:
        return None
    return content, content_type


def _load_preview_image(url):
    cache_path = _preview_cache_path(url)
    if cache_path.is_file():
        try:
            cache_age = time.time() - cache_path.stat().st_mtime
        except OSError:
            cache_age = PREVIEW_CACHE_MAX_AGE_SECONDS
        if cache_age < PREVIEW_CACHE_MAX_AGE_SECONDS:
            cached_image = _read_cached_preview_image(cache_path)
            if cached_image is not None:
                return cached_image

    content = bytearray()
    with requests.get(url, stream=True, timeout=(5, 30)) as response:
        response.raise_for_status()
        content_type = (
            response.headers.get("Content-Type", "")
            .split(";", 1)[0]
            .strip()
            .lower()
        )
        if not content_type.startswith("image/"):
            raise ValueError(
                f"Preview URL returned non-image content: {content_type}"
            )
        for chunk in response.iter_content(
            chunk_size=PREVIEW_IMAGE_CHUNK_SIZE
        ):
            if not chunk:
                continue
            if len(content) + len(chunk) > MAX_PREVIEW_IMAGE_BYTES:
                raise ValueError(f"Preview image is too large: {url}")
            content.extend(chunk)
    content = bytes(content)

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(
        prefix=f".{cache_path.name}.", dir=cache_path.parent
    )
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(PREVIEW_CACHE_MAGIC)
            file.write(json.dumps(content_type).encode("utf-8") + b"\n")
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary_path, cache_path)
    except Exception:
        os.unlink(temporary_path)
        raise
    return content, content_type


def get_gallery_assets(data):
    categories = {}
    subcategories = {}
    for category in data.get("categories", []):
        category_id = category.get("id")
        if category_id:
            categories[category_id] = _display_name(
                category.get("localizedNameKey"), "AerialCategory"
            )
        for subcategory in category.get("subcategories", []):
            subcategory_id = subcategory.get("id")
            if subcategory_id:
                subcategories[subcategory_id] = _display_name(
                    subcategory.get("localizedNameKey"), "AerialSubcategory"
                )

    gallery_assets = []
    seen_ids = set()
    for asset in data.get("assets", []):
        asset_id = asset.get("id")
        if not isinstance(asset_id, str) or asset_id in seen_ids:
            continue
        seen_ids.add(asset_id)

        asset_categories = [
            categories[category_id]
            for category_id in asset.get("categories", [])
            if category_id in categories
        ]
        asset_subcategories = [
            subcategories[subcategory_id]
            for subcategory_id in asset.get("subcategories", [])
            if subcategory_id in subcategories
        ]
        preview_image = asset.get("previewImage")
        if not isinstance(preview_image, str) or not preview_image.startswith("https://"):
            preview_image = None
        preview_url = next(
            (
                value
                for key, value in asset.items()
                if key.startswith("url-")
                and ("1080" in key or "720" in key)
                and isinstance(value, str)
                and value.startswith("https://")
            ),
            None,
        )
        if preview_url is None:
            preview_url = asset.get(FOUR_K_URL_KEY)
        if not isinstance(preview_url, str) or not preview_url.startswith("https://"):
            preview_url = None
        download_url = asset.get(FOUR_K_URL_KEY)
        if not isinstance(download_url, str) or not download_url.startswith("https://"):
            download_url = None

        gallery_assets.append(
            {
                "id": asset_id,
                "name": asset.get("accessibilityLabel")
                or asset.get("localizedNameKey")
                or asset_id,
                "categories": asset_categories,
                "subcategories": asset_subcategories,
                "preview_image": preview_image,
                "preview_url": preview_url,
                "download_url": download_url,
                "downloadable": download_url is not None,
            }
        )
    return gallery_assets


def _remote_video_size(url):
    with requests.head(
        url, timeout=(5, 15), allow_redirects=True
    ) as response:
        response.raise_for_status()
        content_length = response.headers.get("Content-Length")
    try:
        size = int(content_length)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Video size is unavailable: {url}") from error
    if size <= 0:
        raise ValueError(f"Video size is unavailable: {url}")
    return size


def load_selected_ids(path, gallery_assets):
    if not path.exists():
        return {
            asset["id"] for asset in gallery_assets if asset["downloadable"]
        }

    selected_ids = read_selection_ids(path)
    valid_ids = {
        asset["id"] for asset in gallery_assets if asset["downloadable"]
    }
    return selected_ids & valid_ids


def read_selection_ids(path):
    with path.open(encoding="utf-8") as file:
        selection = json.load(file)
    if not isinstance(selection, dict):
        raise ValueError(f"Invalid selection file: {path}")
    selected_ids = selection.get("selected_ids")
    if selection.get("version") != 1 or not isinstance(selected_ids, list):
        raise ValueError(f"Invalid selection file: {path}")
    if any(not isinstance(asset_id, str) for asset_id in selected_ids):
        raise ValueError(f"Invalid selection file: {path}")
    return set(selected_ids)


def save_selection(path, selected_ids):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(
                {"version": 1, "selected_ids": sorted(selected_ids)},
                file,
                indent=2,
            )
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary_path, path)
    except Exception:
        os.unlink(temporary_path)
        raise


def load_sync_state(path):
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as file:
        state = json.load(file)
    if (
        not isinstance(state, dict)
        or state.get("version") != 1
        or not isinstance(state.get("files"), dict)
        or any(not isinstance(record, dict) for record in state["files"].values())
    ):
        raise ValueError(f"Invalid sync state file: {path}")
    return state["files"]


def save_sync_state(path, files):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump({"version": 1, "files": files}, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary_path, path)
    except Exception:
        os.unlink(temporary_path)
        raise


def _gallery_html(
    assets, selected_ids, token, sync_command="uv run app.py --sync"
):
    browser_assets = []
    for asset in assets:
        browser_asset = {
            key: value
            for key, value in asset.items()
            if key not in {"preview_image", "download_url"}
        }
        browser_asset["has_preview_image"] = bool(asset["preview_image"])
        browser_assets.append(browser_asset)
    assets_json = json.dumps(browser_assets, ensure_ascii=False)
    assets_json = (
        assets_json.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )
    token_json = json.dumps(token)
    sync_command_json = (
        json.dumps(sync_command)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )
    return (
        """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Choose your aerials</title>
<style>
:root { color-scheme: light dark; font: 15px system-ui, sans-serif; }
body { margin: 0; background: Canvas; color: CanvasText; }
header { position: sticky; top: 0; z-index: 2; padding: 1rem 1.5rem;
  background: Canvas; border-bottom: 1px solid #8886; }
h1 { margin: 0 0 .4rem; font-size: 1.35rem; }
.hint { margin: 0 0 .8rem; color: GrayText; }
.filters { display: flex; flex-wrap: wrap; gap: .5rem; align-items: center; }
input, select, button { font: inherit; padding: .5rem; }
#search { min-width: 16rem; flex: 1; }
#count { margin-left: auto; font-weight: 600; }
#status { min-height: 1.4em; margin-top: .5rem; }
main { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 1rem; padding: 1rem 1.5rem; }
article { display: flex; flex-direction: column; overflow: hidden;
  border: 1px solid #8886; border-radius: .6rem; }
article.selected { border-color: #0a84ff; box-shadow: 0 0 0 1px #0a84ff; }
.preview { position: relative; flex: 0 0 auto; aspect-ratio: 16 / 9; background: #222;
  display: grid; place-items: center; }
.preview img, .preview video { width: 100%; height: 100%; object-fit: cover; }
.preview button { color: white; background: #333; border: 1px solid #777;
  border-radius: .4rem; }
.preview .preview-select { position: absolute; inset: 0; width: 100%; height: 100%;
  padding: 0; border: 0; border-radius: 0; background: transparent; cursor: pointer; }
.preview .preview-select:disabled { cursor: default; }
.preview .preview-trigger { position: absolute; z-index: 1; top: 50%; left: 50%;
  transform: translate(-50%, -50%); padding: .55rem .8rem;
  display: grid; place-items: center; cursor: pointer; }
.preview .preview-trigger.has-image { width: 3rem; height: 3rem; padding: 0;
  border: 0; border-radius: 50%; background: #0009; }
.preview .preview-trigger:not(.has-image) { width: auto; height: auto; }
.preview .preview-trigger.has-image::after { content: "▶"; color: white; }
.details { display: block; flex: 1; width: 100%; padding: .75rem;
  border: 0; background: transparent; color: inherit; font: inherit;
  text-align: left; }
.details.clickable { cursor: pointer; }
.details:disabled { cursor: default; opacity: 1; }
article.selected .details { background: #0a84ff; color: white; }
.title { display: block; margin: 0 0 .3rem; padding: .5rem .65rem;
  border-radius: .35rem; font-weight: 650; }
.meta { display: block; color: GrayText; font-size: .82rem;
  overflow-wrap: anywhere; }
article.selected .meta { color: rgba(255, 255, 255, .85); }
.unavailable { color: #b66; }
article.selected .unavailable { color: white; }
</style>
</head>
<body>
<header>
  <h1>Choose your aerials</h1>
  <p class="hint">Select the videos you want in your shuffle, then click Save
  selection. After saving, paste the copied sync command into Terminal to
  apply your changes.</p>
  <div class="filters">
    <input id="search" type="search" placeholder="Search name or ID (⌘F)"
      aria-keyshortcuts="Meta+F">
    <select id="category"><option value="">All categories</option></select>
    <select id="selection-filter" aria-label="Filter by selection">
      <option value="all">All selection statuses</option>
      <option value="selected">Selected only</option>
      <option value="unselected">Unselected only</option>
    </select>
    <button id="select-visible" type="button">Select visible</button>
    <button id="clear-visible" type="button">Deselect visible</button>
    <span id="count"></span>
    <button id="save" type="button">Save selection</button>
  </div>
  <div id="status" role="status"></div>
</header>
<main id="gallery"></main>
<script id="asset-data" type="application/json">__ASSETS_JSON__</script>
<script>
const assets = JSON.parse(document.getElementById("asset-data").textContent);
const token = __TOKEN__;
const syncCommand = __SYNC_COMMAND__;
const selected = new Set(__SELECTED__);
const videoSizes = new Map();
const resolvedVideoSizes = new Map();
const gallery = document.getElementById("gallery");
const search = document.getElementById("search");
const category = document.getElementById("category");
const selectionFilter = document.getElementById("selection-filter");
const count = document.getElementById("count");
const status = document.getElementById("status");
const saveButton = document.getElementById("save");
let saving = false;
let lastSavedSelection = null;

function formatVideoSize(sizeBytes) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let size = sizeBytes;
  let unitIndex = 0;
  while (size >= 1000 && unitIndex < units.length - 1) {
    size /= 1000;
    unitIndex += 1;
  }
  return `${new Intl.NumberFormat(undefined, {maximumFractionDigits: 1})
    .format(size)} ${units[unitIndex]}`;
}

function requestVideoSize(item) {
  let sizeRequest = videoSizes.get(item.id);
  if (!sizeRequest) {
    sizeRequest = fetch(`/size/${encodeURIComponent(item.id)}`)
      .then(response => {
        if (!response.ok) throw new Error("Could not retrieve video size.");
        return response.json();
      })
      .then(result => {
        if (!Number.isSafeInteger(result.size_bytes) || result.size_bytes <= 0) {
          throw new Error("Server returned an invalid video size.");
        }
        return result.size_bytes;
      })
      .catch(error => {
        console.error(`Could not retrieve video size for ${item.id}:`, error);
        return null;
      })
      .then(size => {
        resolvedVideoSizes.set(item.id, size);
        updateCount();
        return size;
      });
    videoSizes.set(item.id, sizeRequest);
  }
  return sizeRequest;
}

function loadVideoSize(item, meta) {
  requestVideoSize(item).then(size => {
    const displaySize = size === null ? "Size unavailable" : formatVideoSize(size);
    if (meta.isConnected) {
      meta.textContent = `${meta.dataset.baseText} · ${displaySize}`;
    }
  });
}

const sizeObserver = "IntersectionObserver" in window
  ? new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        sizeObserver.unobserve(entry.target);
        const item = assets.find(asset => asset.id === entry.target.dataset.assetId);
        if (item) loadVideoSize(item, entry.target);
      }
    })
  : null;

function selectionKey(ids) {
  return JSON.stringify([...ids].sort());
}

function updateSaveButton() {
  saveButton.disabled = saving ||
    (lastSavedSelection !== null &&
      selectionKey(selected) === lastSavedSelection);
}

function markSelectionChanged() {
  updateSaveButton();
  if (lastSavedSelection !== null && !saving) {
    status.textContent = selectionKey(selected) === lastSavedSelection
      ? "Selection matches the saved selection."
      : "Selection changed. Save again to update it and copy the sync command.";
  }
}

for (const name of [...new Set(assets.flatMap(item => item.categories))].sort()) {
  const option = document.createElement("option");
  option.value = name;
  option.textContent = name;
  category.append(option);
}

function visibleAssets() {
  const query = search.value.trim().toLowerCase();
  return assets.filter(item => {
    const matchesText = !query ||
      item.name.toLowerCase().includes(query) ||
      item.id.toLowerCase().includes(query) ||
      item.categories.join(" ").toLowerCase().includes(query) ||
      item.subcategories.join(" ").toLowerCase().includes(query);
    const matchesCategory = !category.value ||
      item.categories.includes(category.value);
    const matchesSelection =
      selectionFilter.value === "all" ||
      (selectionFilter.value === "selected" && selected.has(item.id)) ||
      (selectionFilter.value === "unselected" && !selected.has(item.id));
    return matchesText && matchesCategory && matchesSelection;
  });
}

function playVideoPreview(preview, item) {
  const video = document.createElement("video");
  video.controls = true;
  video.muted = true;
  video.playsInline = true;
  video.preload = "none";
  video.src = item.preview_url;
  preview.replaceChildren(video);
  video.play().catch(() => {
    status.textContent = "Preview could not be played.";
  });
}

function createPreviewImage(item, alt) {
  const image = document.createElement("img");
  image.src = `/preview/${encodeURIComponent(item.id)}`;
  image.alt = alt;
  image.loading = "lazy";
  image.decoding = "async";
  image.addEventListener("error", () => {
    const unavailable = document.createElement("span");
    unavailable.textContent = "Preview image unavailable";
    image.replaceWith(unavailable);
  }, { once: true });
  return image;
}

function toggleSelection(item, card, details, previewSelection) {
  if (!item.downloadable) return;
  const isSelected = !selected.has(item.id);
  if (isSelected) selected.add(item.id);
  else selected.delete(item.id);
  details.setAttribute("aria-pressed", String(isSelected));
  details.setAttribute(
    "aria-label",
    isSelected
      ? `Remove ${item.name} from shuffle`
      : `Add ${item.name} to shuffle`
  );
  previewSelection?.setAttribute("aria-pressed", String(isSelected));
  card.classList.toggle("selected", isSelected);
  if (
    (selectionFilter.value === "selected" && !isSelected) ||
    (selectionFilter.value === "unselected" && isSelected)
  ) {
    card.remove();
  }
  updateCount();
  markSelectionChanged();
}

function render() {
  gallery.replaceChildren();
  for (const item of visibleAssets()) {
    const card = document.createElement("article");
    card.classList.toggle("selected", selected.has(item.id));
    const preview = document.createElement("div");
    preview.className = "preview";
    let previewSelection = null;
    if (item.has_preview_image) {
      previewSelection = document.createElement("button");
      previewSelection.type = "button";
      previewSelection.className = "preview-select";
      previewSelection.disabled = !item.downloadable;
      previewSelection.setAttribute(
        "aria-label",
        `Toggle selection for ${item.name}`
      );
      previewSelection.setAttribute(
        "aria-pressed",
        String(selected.has(item.id))
      );
      previewSelection.append(createPreviewImage(item, ""));
      preview.append(previewSelection);
    }

    if (item.preview_url) {
      const play = document.createElement("button");
      play.type = "button";
      play.className = `preview-trigger${item.has_preview_image ? " has-image" : ""}`;
      play.setAttribute("aria-label", `Play video preview of ${item.name}`);
      if (item.has_preview_image) {
        play.title = "Play video preview";
      } else {
        play.textContent = "Play video preview";
      }
      play.addEventListener("click", () => playVideoPreview(preview, item));
      preview.append(play);
    } else if (!item.has_preview_image) {
      const unavailable = document.createElement("span");
      unavailable.textContent = "No preview available";
      preview.append(unavailable);
    }

    const details = document.createElement("button");
    details.type = "button";
    details.className = item.downloadable ? "details clickable" : "details";
    details.disabled = !item.downloadable;
    details.setAttribute("aria-pressed", String(selected.has(item.id)));
    details.setAttribute(
      "aria-label",
      selected.has(item.id)
        ? `Remove ${item.name} from shuffle`
        : `Add ${item.name} to shuffle`
    );
    const title = document.createElement("span");
    title.className = "title";
    title.textContent = item.name;
    const meta = document.createElement("span");
    meta.className = "meta";
    const metadata = [...item.categories, ...item.subcategories];
    meta.textContent = `${metadata.join(" · ") || "Uncategorized"} · ${item.id}`;
    if (item.downloadable) {
      meta.dataset.assetId = item.id;
      meta.dataset.baseText = meta.textContent;
      if (sizeObserver) sizeObserver.observe(meta);
      else loadVideoSize(item, meta);
    }
    details.append(title, meta);
    details.addEventListener("click", () =>
      toggleSelection(item, card, details, previewSelection)
    );
    previewSelection?.addEventListener("click", () =>
      toggleSelection(item, card, details, previewSelection)
    );
    card.append(preview, details);
    gallery.append(card);
  }
  updateCount();
  updateSaveButton();
}

function updateCount() {
  const selectedAssets = assets.filter(
    item => selected.has(item.id) && item.downloadable
  );
  for (const item of selectedAssets) requestVideoSize(item);

  const pendingCount = selectedAssets.filter(
    item => !resolvedVideoSizes.has(item.id)
  ).length;
  const unavailableCount = selectedAssets.filter(
    item => resolvedVideoSizes.get(item.id) === null
  ).length;
  const totalSize = selectedAssets.reduce(
    (total, item) => total + (resolvedVideoSizes.get(item.id) || 0),
    0
  );
  let label = `${selected.size} selected`;
  if (pendingCount) {
    label += " · Calculating total size…";
  } else if (unavailableCount) {
    label += totalSize
      ? ` · ${formatVideoSize(totalSize)} + ${unavailableCount} unavailable`
      : ` · Size unavailable for ${unavailableCount}`;
  } else if (selectedAssets.length) {
    label += ` · ${formatVideoSize(totalSize)}`;
  }
  count.textContent = label;
}

search.addEventListener("input", render);
document.addEventListener("keydown", event => {
  if (
    event.metaKey &&
    !event.altKey &&
    !event.ctrlKey &&
    !event.shiftKey &&
    event.key.toLowerCase() === "f"
  ) {
    event.preventDefault();
    search.focus();
    search.select();
  }
});
category.addEventListener("change", render);
selectionFilter.addEventListener("change", render);
document.getElementById("select-visible").addEventListener("click", () => {
  for (const item of visibleAssets()) if (item.downloadable) selected.add(item.id);
  render();
  markSelectionChanged();
});
document.getElementById("clear-visible").addEventListener("click", () => {
  for (const item of visibleAssets()) selected.delete(item.id);
  render();
  markSelectionChanged();
});
saveButton.addEventListener("click", async () => {
  if (saving) return;
  saving = true;
  updateSaveButton();
  status.textContent = "Saving…";
  const requestedIds = [...selected];
  const requestedSelection = selectionKey(requestedIds);
  const clipboardCopy = navigator.clipboard
    ? navigator.clipboard.writeText(syncCommand).then(
        () => true,
        () => false
      )
    : Promise.resolve(false);
  try {
    const response = await fetch("/save", {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-Curation-Token": token},
      body: JSON.stringify({selected_ids: requestedIds})
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Could not save selection.");
    lastSavedSelection = requestedSelection;
    const copied = await clipboardCopy;
    const savedMessage = copied
      ? `${result.count} videos saved. Sync command copied to clipboard: ${syncCommand}`
      : `${result.count} videos saved. Automatic clipboard copy was unavailable. Run: ${syncCommand}`;
    status.textContent = selectionKey(selected) === requestedSelection
      ? savedMessage
      : `${savedMessage} The selection changed while saving; save again to apply those changes.`;
  } catch (error) {
    status.textContent = error.message;
  } finally {
    saving = false;
    updateSaveButton();
  }
});
window.addEventListener("pagehide", () => {
  fetch("/close", {
    method: "POST",
    headers: {"X-Curation-Token": token},
    keepalive: true
  }).catch(() => {});
});
render();
</script>
</body>
</html>"""
        .replace("__ASSETS_JSON__", assets_json)
        .replace("__TOKEN__", token_json)
        .replace("__SYNC_COMMAND__", sync_command_json)
        .replace("__SELECTED__", json.dumps(sorted(selected_ids)))
    )


def open_gallery(data, sync_command):
    assets = get_gallery_assets(data)
    if not assets:
        raise ValueError("The manifest contains no aerial assets.")
    if not any(asset["downloadable"] for asset in assets):
        raise ValueError("The manifest contains no downloadable 4K aerials.")

    path = selection_path()
    selected_ids = load_selected_ids(path, assets)

    token = secrets.token_urlsafe(24)
    closed = threading.Event()
    assets_by_id = {asset["id"]: asset for asset in assets}
    truststore.inject_into_ssl()

    class GalleryHandler(BaseHTTPRequestHandler):
        def _respond(self, status_code, body, content_type="application/json"):
            encoded = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(status_code)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self):
            if self.headers.get("Host") not in {
                f"127.0.0.1:{self.server.server_port}",
                f"localhost:{self.server.server_port}",
            }:
                self._respond(403, '{"error":"Request not authorized."}')
                return
            request_path = urlparse(self.path).path
            if request_path == "/":
                page = _gallery_html(assets, selected_ids, token, sync_command)
                self._respond(200, page, "text/html")
                return
            if request_path.startswith("/preview/"):
                asset_id = unquote(request_path.removeprefix("/preview/"))
                asset = assets_by_id.get(asset_id)
                if not asset or not asset["preview_image"]:
                    self._respond(404, '{"error":"Preview image not found."}')
                    return
                try:
                    image, content_type = _load_preview_image(
                        asset["preview_image"]
                    )
                except (OSError, requests.RequestException, ValueError) as error:
                    print(f"Could not load preview image for {asset_id}: {error}")
                    self._respond(
                        502,
                        '{"error":"Could not load preview image."}',
                    )
                    return
                self._respond(200, image, content_type)
                return
            if request_path.startswith("/size/"):
                asset_id = unquote(request_path.removeprefix("/size/"))
                asset = assets_by_id.get(asset_id)
                if not asset or not asset["download_url"]:
                    self._respond(404, '{"error":"Video size not found."}')
                    return
                try:
                    size = _remote_video_size(asset["download_url"])
                except (requests.RequestException, ValueError) as error:
                    print(f"Could not retrieve video size for {asset_id}: {error}")
                    self._respond(
                        502,
                        '{"error":"Could not retrieve video size."}',
                    )
                    return
                self._respond(200, json.dumps({"size_bytes": size}))
                return
            self._respond(404, '{"error":"Not found."}')

        def do_POST(self):
            request_path = urlparse(self.path).path
            valid_host = self.headers.get("Host") in {
                f"127.0.0.1:{self.server.server_port}",
                f"localhost:{self.server.server_port}",
            }
            valid_token = secrets.compare_digest(
                self.headers.get("X-Curation-Token", ""), token
            )
            if request_path == "/close":
                if not valid_host or not valid_token:
                    self._respond(403, '{"error":"Request not authorized."}')
                    return
                self._respond(204, b"")
                closed.set()
                return
            if (
                request_path != "/save"
                or not valid_host
                or not valid_token
            ):
                self._respond(403, '{"error":"Request not authorized."}')
                return
            try:
                content_length = int(self.headers.get("Content-Length", "0"))
                if content_length <= 0 or content_length > 1_000_000:
                    raise ValueError("Invalid selection request size.")
                payload = json.loads(self.rfile.read(content_length))
                if not isinstance(payload, dict):
                    raise ValueError("Selection request must be a JSON object.")
                requested_ids = payload.get("selected_ids")
                valid_ids = {
                    asset["id"] for asset in assets if asset["downloadable"]
                }
                if (
                    not isinstance(requested_ids, list)
                    or any(not isinstance(asset_id, str) for asset_id in requested_ids)
                    or not set(requested_ids).issubset(valid_ids)
                ):
                    raise ValueError("Selection contains invalid aerial IDs.")
                if not requested_ids:
                    raise ValueError("Select at least one aerial.")
                save_selection(path, set(requested_ids))
            except (ValueError, json.JSONDecodeError) as error:
                self._respond(400, json.dumps({"error": str(error)}))
                return
            self._respond(
                200,
                json.dumps({"count": len(set(requested_ids))}),
            )

        def log_message(self, _format, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), GalleryHandler)
    server.timeout = 0.5
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Opening the local aerial selection gallery: {url}")
    if not webbrowser.open(url):
        print("Open the URL above in your browser.")
    try:
        while not closed.is_set():
            server.handle_request()
    except KeyboardInterrupt:
        print("\nGallery closed.")
    finally:
        server.server_close()
