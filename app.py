from typing import List, Dict

import argparse
import json
import math
import os
import os.path
import random
import requests
import shlex
import stat
import tqdm
import platform
import sqlite3
import subprocess
import sys
import tempfile
import threading
import truststore
from concurrent.futures import ThreadPoolExecutor, as_completed
from iterfzf import iterfzf
from requests.exceptions import ChunkedEncodingError
from urllib3.exceptions import ProtocolError

import curation

# CONSTANTS
LEGACY_JSON_FILE_PATH = (
    "/Library/Application Support/com.apple.idleassetsd/Customer/entries.json"
)
LEGACY_AERIAL_FOLDER_PATH = (
    "/Library/Application Support/com.apple.idleassetsd/Customer/4KSDR240FPS/"
)
TAHOE_JSON_FILE_PATH = os.path.expanduser(
    "~/Library/Application Support/com.apple.wallpaper/aerials/manifest/entries.json"
)
TAHOE_AERIAL_FOLDER_PATH = os.path.expanduser(
    "~/Library/Application Support/com.apple.wallpaper/aerials/videos/"
)

# Tahoe (macOS 26+) moved aerials out of /Library/.../idleassetsd into ~/Library/.../wallpaper.
# Detect by OS version, not by the legacy entries.json: upgrading to Tahoe leaves the old
# files behind (#21). Pre-Tahoe is 10.x-15.x; Tahoe reports 26, or 16 to Pythons built
# against an older SDK (SYSTEM_VERSION_COMPAT), so anything >= 16 is Tahoe or newer.
IS_LEGACY = int(platform.mac_ver()[0].split(".")[0]) < 16
JSON_FILE_PATH = LEGACY_JSON_FILE_PATH if IS_LEGACY else TAHOE_JSON_FILE_PATH
AERIAL_FOLDER_PATH = LEGACY_AERIAL_FOLDER_PATH if IS_LEGACY else TAHOE_AERIAL_FOLDER_PATH

QUERY = "UPDATE ZASSET SET ZLASTDOWNLOADED = 718364962.0204;"  # noqa ~ Ignores styling warnings

# Number of bytes to request per streamed chunk.
CHUNK_SIZE = 32 * 1024
# Maximum number of attempts per aerial before giving up.
MAX_RETRY = 5


def _remote_file_size(url):
    with requests.head(
        url, timeout=(5, 30), allow_redirects=True
    ) as response:
        response.raise_for_status()
        content_length = response.headers.get("content-length")
    try:
        size = int(content_length)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Could not determine video size: {url}") from error
    if size <= 0:
        raise ValueError(f"Could not determine video size: {url}")
    return size


def _format_size(size):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            value = f"{size:.1f}" if unit != "B" else str(size)
            return f"{value} {unit}"
        size /= 1024


def _unselected_library_files(assets, selected_ids, library_directory):
    files = []
    for asset in assets:
        asset_id = asset["id"]
        if (
            not asset.get("url-4K-SDR-240FPS")
            or asset_id in selected_ids
            or not asset_id
            or os.path.basename(asset_id) != asset_id
        ):
            continue
        for suffix in (".mov", ".mov.downloading"):
            path = os.path.join(library_directory, asset_id + suffix)
            try:
                file_stat = os.lstat(path)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(file_stat.st_mode):
                allocated_size = getattr(file_stat, "st_blocks", None)
                if allocated_size is None:
                    allocated_size = file_stat.st_size
                else:
                    allocated_size *= 512
                files.append((asset_id, path, allocated_size))
    return files


def _delete_unselected_library_files(files, assume_yes=False):
    if not files:
        return
    video_count = len({asset_id for asset_id, _, _ in files})
    freed_size = sum(size for _, _, size in files)
    video_word = "video" if video_count == 1 else "videos"
    prompt = (
        f"Delete {video_count} unselected {video_word} from the private "
        f"library and free up to {_format_size(freed_size)}? [y/N]: "
    )
    if not assume_yes and input(prompt).strip().lower() != "y":
        print("Keeping unselected videos in the private library.")
        return
    for _, path, _ in files:
        os.unlink(path)
    print(
        f"Deleted {video_count} unselected {video_word} from the private "
        f"library (up to {_format_size(freed_size)} of disk space reclaimed)."
    )


def _format_remaining_time(seconds):
    if seconds is None or not math.isfinite(seconds):
        return "estimating..."
    remaining_minutes = max(0, math.ceil(seconds / 60))
    hours, minutes = divmod(remaining_minutes, 60)
    if hours:
        return f"{hours} h {minutes:02d} m left"
    return f"{minutes} m left"


def _update_overall_progress(progress, downloaded_bytes):
    progress.update(downloaded_bytes)
    progress_data = progress.format_dict
    rate = progress_data.get("rate")
    total = progress_data.get("total")
    downloaded = progress_data.get("n", 0)
    seconds_left = (
        max(0, total - downloaded) / rate
        if rate and total is not None and math.isfinite(rate)
        else None
    )
    progress.set_postfix_str(
        _format_remaining_time(seconds_left), refresh=False
    )


def _build_download_plan(aerials, destination_directory):
    downloadable = [
        aerial for aerial in aerials if aerial.get("url-4K-SDR-240FPS")
    ]

    def plan_aerial(aerial):
        url = aerial["url-4K-SDR-240FPS"].replace("\\", "")
        remote_size = _remote_file_size(url)
        file_path = os.path.join(destination_directory, aerial["id"] + ".mov")
        if os.path.isfile(file_path) and os.path.getsize(file_path) == remote_size:
            remaining_size = 0
        else:
            partial_path = file_path + ".downloading"
            try:
                resume_position = os.path.getsize(partial_path)
            except FileNotFoundError:
                resume_position = 0
            if resume_position > remote_size:
                resume_position = 0
            remaining_size = remote_size - resume_position
        return aerial["id"], {
            "remote_size": remote_size,
            "remaining_size": remaining_size,
        }

    if not downloadable:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(downloadable))) as executor:
        futures = [executor.submit(plan_aerial, aerial) for aerial in downloadable]
        return dict(future.result() for future in as_completed(futures))


def check_permissions():
    """
    Enforce the correct invocation for the detected macOS variant.
    Legacy writes to /Library and requires sudo. Tahoe writes to ~/Library
    and must NOT use sudo (would download as root into the user's home).
    """
    is_root = os.geteuid() == 0
    if IS_LEGACY and not is_root:
        print("Legacy macOS detected: must run with sudo.")
        sys.exit(1)
    if not IS_LEGACY and is_root:
        print("Tahoe or newer detected: do NOT run with sudo.")
        sys.exit(1)


def load_manifest(path):
    """
    Load and parse the aerials manifest JSON.
    Args:
        path: Path to the aerials manifest (entries.json)

    Returns:
        The parsed manifest as a dict.
    """
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        sys.exit(
            f"Could not find the aerials manifest at:\n  {path}\n"
            "Open System Settings > Wallpaper once so macOS creates it, "
            "or this macOS version may not be supported yet."
        )


def get_aerials(data):
    """
    Get the list of aerials from a parsed manifest.
    Args:
        data: Parsed manifest dict

    Returns:
        The list of aerial asset objects.
    """
    return data["assets"]


def download_aerial(
    url: str,
    file_path: str,
    name: str,
    resume_pos: int = 0,
    total_size=None,
    overall_progress=None,
    cancellation_event=None,
):
    """
    Download an aerial from a URL
    Args:
        url: URL for the aerial
        file_path: File path to save the aerial
        name: Name of the aerial
        resume_pos: Resume the download from this position
        total_size: Known remote size, if already checked
        overall_progress: Optional progress bar shared by a batch download

    Returns:
        True when complete, or False when cancelled.

    """
    total = total_size if total_size is not None else _remote_file_size(url)

    headers = {"Range": f"bytes={resume_pos}-"}

    with requests.get(
        url, stream=True, headers=headers, timeout=(5, 30)
    ) as r:
        r.raise_for_status()

        with open(file_path, "wb" if resume_pos == 0 else "ab") as f:
            if overall_progress is None:
                progress = tqdm.tqdm(
                    desc=name,
                    total=total,
                    miniters=1,
                    unit="B",
                    unit_scale=True,
                    unit_divisor=1024,
                    initial=resume_pos,
                )
            else:
                progress = overall_progress
            if overall_progress is None:
                with progress as pb:
                    for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                        if cancellation_event and cancellation_event.is_set():
                            return False
                        f.write(chunk)
                        pb.update(len(chunk))
            else:
                for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                    if cancellation_event and cancellation_event.is_set():
                        return False
                    f.write(chunk)
                    _update_overall_progress(progress, len(chunk))
    return True


def update_sql():
    """
    Update SQL database for downloaded aerials
    Returns:
        None

    """
    con = sqlite3.connect(
        "/Library/Application Support/com.apple.idleassetsd/Aerial.sqlite"
    )
    cur = con.cursor()
    cur.execute("VACUUM;")
    cur.execute(QUERY)
    con.commit()
    con.close()


def kill_service():
    """
    Kill idleassetsd service
    Returns:
        None

    """
    # idleassetsd
    subprocess.run(["killall", "idleassetsd"])


def is_file_complete(file_path, url, remote_size=None):
    """
    Check if the aerial finished downloading by comparing the local file size
    against the remote content length.
    Args:
        file_path: File path to the aerial
        url: URL for the aerial

    Returns:
        True if the file exists locally and matches the remote size.
    """
    if not os.path.exists(file_path):
        return False
    local_size = os.path.getsize(file_path)
    remote_size = remote_size if remote_size is not None else _remote_file_size(url)
    return local_size == remote_size


def download_aerials_parallel(
    aerial,
    max_retry=MAX_RETRY,
    destination_directory=None,
    remote_size=None,
    overall_progress=None,
    planned_remaining_size=0,
    cancellation_event=None,
):
    """
    Download a single aerial, resuming and retrying on network errors.
    Args:
        aerial: Which aerial to download
        max_retry: Maximum number of attempts

    Returns:
        None on success or skip, or an error string describing the failure.
    """
    if "url-4K-SDR-240FPS" not in aerial:
        return None
    if cancellation_event and cancellation_event.is_set():
        return None

    url = aerial["url-4K-SDR-240FPS"].replace("\\", "")
    destination_directory = destination_directory or AERIAL_FOLDER_PATH
    file_path = os.path.join(destination_directory, aerial["id"] + ".mov")
    name = f"{aerial['accessibilityLabel']}: {aerial['id']}.mov"

    # Skip only when the existing file is present AND the correct, complete size.
    file_is_complete = (
        is_file_complete(file_path, url, remote_size)
        if remote_size is not None
        else is_file_complete(file_path, url)
    )
    if file_is_complete:
        if overall_progress and planned_remaining_size:
            _update_overall_progress(
                overall_progress, planned_remaining_size
            )
        return None

    downloading_path = file_path + ".downloading"
    if remote_size is not None and os.path.exists(downloading_path):
        resume_pos = os.path.getsize(downloading_path)
        if resume_pos > remote_size:
            os.unlink(downloading_path)
            resume_pos = 0
        elif resume_pos == remote_size:
            os.replace(downloading_path, file_path)
            return None
    for attempt in range(1, max_retry + 1):
        if cancellation_event and cancellation_event.is_set():
            return None
        try:
            resume_pos = (
                os.path.getsize(downloading_path)
                if os.path.exists(downloading_path)
                else 0
            )
            completed = download_aerial(
                url,
                downloading_path,
                name,
                resume_pos=resume_pos,
                total_size=remote_size,
                overall_progress=overall_progress,
                cancellation_event=cancellation_event,
            )
            if not completed or (
                cancellation_event and cancellation_event.is_set()
            ):
                return None
            os.rename(downloading_path, file_path)
            return None
        except (ChunkedEncodingError, ProtocolError) as e:
            # Transient network error — loop to resume from where we stopped.
            if attempt >= max_retry:
                return f"{name}: maximum retries reached ({attempt}). {e!r}"
        except Exception as e:
            # Non-recoverable error (HTTP error, disk, etc.) — do not retry.
            return f"{name}: {e!r}"
    return None


def choose_category(data):
    """
    Choose a category for aerials
    Args:
        data: Parsed manifest dict

    Returns:
        chosen_category_obj: Chosen category object, or {} for "All"
    """
    print("Select aerial category:")

    categories = []
    for i, category in enumerate(data["categories"], start=1):
        print(f"{i}. " + category["localizedNameKey"].replace("AerialCategory", ""))
        categories.append(category["localizedNameKey"])

    categories.append("All")
    print(f"{len(categories)}. All")

    chosen_category = categories[prompt_index("Enter category number: ", len(categories))]
    if chosen_category == "All":
        return {}
    for category in data["categories"]:
        if category["localizedNameKey"] == chosen_category:
            return category
    return {}


def choose_subcategory(category_obj):
    """
    Choose a subcategory for a category
    Args:
        category_obj: Category object

    Returns:
        chosen_subcategory_obj: Chosen subcategory object, or {} for "All"
    """
    print(
        "Select a subcategory in "
        + category_obj["localizedNameKey"].replace("AerialCategory", "")
        + ":"
    )

    subcategories = []
    for j, subcat in enumerate(category_obj["subcategories"], start=1):
        print(f"{j}. " + subcat["localizedNameKey"].replace("AerialSubcategory", ""))
        subcategories.append(subcat["localizedNameKey"])

    subcategories.append("All")
    print(f"{len(subcategories)}. All")

    chosen = subcategories[prompt_index("Enter subcategory number: ", len(subcategories))]
    if chosen == "All":
        return {}
    for subcat in category_obj["subcategories"]:
        if subcat["localizedNameKey"] == chosen:
            return subcat
    return {}


def prompt_index(prompt, count):
    """
    Prompt repeatedly until the user enters a valid 1..count integer.
    Args:
        prompt: Text shown at the input prompt
        count: Number of valid options

    Returns:
        The chosen index, zero-based.
    """
    while True:
        choice = input(prompt)
        try:
            idx = int(choice) - 1
        except ValueError:
            print("Please enter a number.")
            continue
        if 0 <= idx < count:
            return idx
        print(f"Please enter a number between 1 and {count}.")


def dedupe_by_id(aerials):
    """
    Remove duplicate aerials, keeping the first occurrence of each id.
    Args:
        aerials: Aerials list

    Returns:
        A new list with duplicate ids removed.
    """
    seen = set()
    unique = []
    for a in aerials:
        if a["id"] not in seen:
            seen.add(a["id"])
            unique.append(a)
    return unique


def download_all_aerials(aerials):
    """
    Download all aerials
    Args:
        aerials: Aerials list

    Returns:
        None
    """
    start_download_of_aerials_list(dedupe_by_id(aerials))


def download_filtered_aerials(aerials, data):
    """
    Download a user-selected subset of aerials
    Args:
        aerials: Aerials list
        data: Parsed manifest dict

    Returns:
        None

    """
    category_obj = choose_category(data)
    subcategory_obj = choose_subcategory(category_obj) if category_obj else {}

    filtered_aerials = []
    for a in dedupe_by_id(aerials):
        if not category_obj:
            filtered_aerials.append(a)
        elif subcategory_obj:
            if subcategory_obj["id"] in a["subcategories"]:
                filtered_aerials.append(a)
        elif category_obj["id"] in a["categories"]:
            filtered_aerials.append(a)

    def aerial_name(aerial: dict):
        """
        Create a formatted name for an aerial
        Args:
            aerial: Aerial object

        Returns:

        """
        return f"""{aerial['accessibilityLabel']} ({aerial['localizedNameKey']})"""

    # Create a generator function to yield the aerial names
    def aerial_generator():
        """
        Generator function to yield the aerial names
        Returns:

        """
        for aerial in filtered_aerials:
            yield aerial_name(aerial)

    # Use iterfzf to allow the user to filter the aerials
    selected_aerials = iterfzf(
        aerial_generator(),
        multi=True,
    )

    if not selected_aerials:
        print("No aerials selected.")
        return

    # Filter filteredAerials based on the user's selection
    filtered_aerials = [
        aerial for aerial in filtered_aerials if aerial_name(aerial) in selected_aerials
    ]

    start_download_of_aerials_list(filtered_aerials)


def start_download_of_aerials_list(
    _list: List[Dict], destination_directory=None, download_plan=None
):
    """
    Start download of aerials list
    Args:
        _list: List[Dict]: Aerials list
        destination_directory: Directory where videos are saved
        download_plan: Optional remote sizes and remaining bytes per aerial

    Returns:
        A list of download errors.

    """
    if download_plan is None:
        print("Downloading " + str(len(_list)) + " aerials")
    else:
        download_count = sum(
            item["remaining_size"] > 0 for item in download_plan.values()
        )
        if download_count:
            print(f"Downloading {download_count} aerials")

    destination_directory = destination_directory or AERIAL_FOLDER_PATH
    os.makedirs(destination_directory, exist_ok=True)

    # Get the number of download threads from the environment variable
    download_threads = int(os.environ.get("DOWNLOAD_THREADS", 1))

    errors = []
    cancellation_event = threading.Event()
    total_download_size = (
        sum(item["remaining_size"] for item in download_plan.values())
        if download_plan is not None
        else 0
    )
    overall_progress = (
        tqdm.tqdm(
            total=total_download_size,
            desc="Total download",
            bar_format="{l_bar}{bar}| {n_fmt}/{total_fmt} {rate_fmt}{postfix}",
            miniters=1,
            unit="B",
            unit_scale=True,
            unit_divisor=1024,
        )
        if total_download_size
        else None
    )
    if overall_progress:
        overall_progress.set_postfix_str("estimating...", refresh=False)
    executor = ThreadPoolExecutor(max_workers=download_threads)
    futures = []
    try:
        for aerial in _list:
            item_plan = (
                download_plan.get(aerial["id"], {})
                if download_plan is not None
                else {}
            )
            futures.append(
                executor.submit(
                    download_aerials_parallel,
                    aerial,
                    MAX_RETRY,
                    destination_directory,
                    item_plan.get("remote_size"),
                    overall_progress,
                    item_plan.get("remaining_size", 0),
                    cancellation_event,
                )
            )
        for future in as_completed(futures):
            try:
                result = future.result()
            except Exception as e:  # pragma: no cover - unexpected escape
                result = repr(e)
            if result:
                errors.append(result)
    except KeyboardInterrupt:
        cancellation_event.set()
        for future in futures:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)
    finally:
        if overall_progress:
            overall_progress.close()

    if errors:
        print(f"\n{len(errors)} download(s) failed:")
        for err in errors:
            print(f"  - {err}")
    return errors


def _copy_with_apfs_clone(source, destination):
    directory = os.path.dirname(destination)
    fd, temporary_path = tempfile.mkstemp(prefix=".aerial-sync-", dir=directory)
    os.close(fd)
    os.unlink(temporary_path)
    try:
        try:
            subprocess.run(
                ["cp", "-c", "-p", source, temporary_path],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as error:
            details = error.stderr.strip() or str(error)
            raise RuntimeError(
                f"Could not create an APFS clone of {source}: {details}"
            ) from error
        os.replace(temporary_path, destination)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)


def _file_matches_state(path, state, source_id):
    if not state or state.get("source_id") != source_id or os.path.islink(path):
        return False
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        return False
    return (
        stat.st_size == state.get("size")
        and stat.st_ino == state.get("inode")
        and stat.st_mtime_ns == state.get("mtime_ns")
    )


def sync_curated_aerials(data, assume_yes=False):
    assets = dedupe_by_id(get_aerials(data))
    gallery_assets = curation.get_gallery_assets(data)
    saved_selection = curation.selection_path()
    if not saved_selection.exists():
        raise ValueError("No saved selection. Run with --curate first.")
    selected_ids = curation.read_selection_ids(saved_selection)
    available_ids = {
        asset["id"] for asset in gallery_assets if asset["downloadable"]
    }
    stale_ids = selected_ids - available_ids
    if stale_ids:
        raise ValueError(
            "The saved selection contains IDs that are no longer available for "
            "4K download. Open the gallery and save it again: "
            + ", ".join(sorted(stale_ids))
        )

    selected_assets = [asset for asset in assets if asset["id"] in selected_ids]
    if not selected_assets:
        raise ValueError("Your selection is empty. Run with --curate first.")

    excluded_assets = [
        asset
        for asset in assets
        if asset.get("url-4K-SDR-240FPS") and asset["id"] not in selected_ids
    ]
    print(
        f"Selected: {len(selected_assets)}; "
        f"unselected 4K slots to map to selected videos: {len(excluded_assets)}."
    )
    print("Checking selected video sizes...")
    library_directory = curation.library_directory()
    download_plan = _build_download_plan(
        selected_assets, os.fspath(library_directory)
    )
    download_size = sum(
        item["remaining_size"] for item in download_plan.values()
    )
    downloads_needed = sum(
        item["remaining_size"] > 0 for item in download_plan.values()
    )
    unselected_library_files = _unselected_library_files(
        assets, selected_ids, os.fspath(library_directory)
    )

    selected_by_id = {asset["id"]: asset for asset in selected_assets}
    sync_state_path = curation.selection_state_path()
    old_state = curation.load_sync_state(sync_state_path)
    previous_selected_ids = {
        asset_id
        for asset_id, record in old_state.items()
        if record.get("source_id") == asset_id
    }
    selection_changed = previous_selected_ids != selected_ids
    excluded_assignments = {}
    for asset in excluded_assets:
        previous = old_state.get(asset["id"], {})
        previous_source = previous.get("source_id")
        if (
            not selection_changed
            and previous_source in selected_by_id
            and _file_matches_state(
                os.path.join(AERIAL_FOLDER_PATH, asset["id"] + ".mov"),
                previous,
                previous_source,
            )
        ):
            excluded_assignments[asset["id"]] = previous_source
        else:
            excluded_assignments[asset["id"]] = random.choice(selected_assets)["id"]

    desired_sources = {
        asset["id"]: asset["id"] for asset in selected_assets
    }
    desired_sources.update(excluded_assignments)
    files_to_sync = [
        asset_id
        for asset_id, source_id in desired_sources.items()
        if not _file_matches_state(
            os.path.join(AERIAL_FOLDER_PATH, asset_id + ".mov"),
            old_state.get(asset_id, {}),
            source_id,
        )
    ]
    if not download_size and not files_to_sync and not unselected_library_files:
        print(
            "Nothing to sync; selected videos and shuffle mappings are "
            "already up to date."
        )
        return True
    if not download_size and not files_to_sync:
        print("Selected videos and shuffle mappings are already up to date.")
        _delete_unselected_library_files(
            unselected_library_files, assume_yes=assume_yes
        )
        return True

    if downloads_needed:
        print(
            f"Download required: {_format_size(download_size)} "
            f"across {downloads_needed} video(s)."
        )
    else:
        print("No download data needs to be transferred.")
    if selection_changed:
        if excluded_assets:
            slot_word = "slot" if len(excluded_assets) == 1 else "slots"
            print(
                f"Selection changed; reshuffling {len(excluded_assets)} "
                f"unselected 4K {slot_word} across "
                f"{len(selected_assets)} selected videos."
            )
        else:
            print("Selection changed; refreshing the installed shuffle files.")
    elif files_to_sync:
        print(
            f"Repairing {len(files_to_sync)} aerial files with outdated "
            "shuffle mappings."
        )
    if not assume_yes and input("Apply this shuffle setup? [y/N]: ").lower() != "y":
        print("Sync cancelled.")
        return False

    errors = start_download_of_aerials_list(
        selected_assets,
        destination_directory=os.fspath(library_directory),
        download_plan=download_plan,
    )
    if errors:
        raise RuntimeError("Could not download every selected aerial; sync stopped.")

    if files_to_sync:
        print(f"Updating {len(files_to_sync)} aerial file(s)...")
    os.makedirs(AERIAL_FOLDER_PATH, exist_ok=True)
    new_state = {}
    for asset_id, source_id in desired_sources.items():
        source_path = os.path.join(
            os.fspath(library_directory), source_id + ".mov"
        )
        destination_path = os.path.join(
            AERIAL_FOLDER_PATH, asset_id + ".mov"
        )
        previous = old_state.get(asset_id, {})
        if not _file_matches_state(destination_path, previous, source_id):
            _copy_with_apfs_clone(source_path, destination_path)
        stat = os.stat(destination_path)
        new_state[asset_id] = {
            "source_id": source_id,
            "size": stat.st_size,
            "inode": stat.st_ino,
            "mtime_ns": stat.st_mtime_ns,
        }

    curation.save_sync_state(sync_state_path, new_state)
    if IS_LEGACY:
        print("Updating Aerials Database")
        update_sql()
        print("Restarting service")
        kill_service()
    else:
        print(
            "Done. On Tahoe, close and reopen System Settings > Wallpaper "
            "(or Screen Saver) for the updated shuffle to appear."
        )
    _delete_unselected_library_files(
        unselected_library_files, assume_yes=assume_yes
    )
    return True


def choose_aerials(data):
    """
    Choose specific aerials or download all aerials
    Args:
        data: Parsed manifest dict

    Returns:
        None
    """
    print("Select an option:")
    print("1. Choose aerials manually")
    print("2. Download all aerials")
    choice = input("Enter option number: ")

    aerials = get_aerials(data)

    if choice == "2":
        download_all_aerials(aerials)
    elif choice == "1":
        download_filtered_aerials(aerials, data)
    else:
        print("Unknown option.")


def main():
    """Entry point: load the manifest, prompt, download, then refresh macOS."""
    parser = argparse.ArgumentParser(description="Download and curate macOS aerials.")
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument(
        "--curate",
        action="store_true",
        help="open the local gallery to choose videos for your shuffle",
    )
    commands.add_argument(
        "--sync",
        action="store_true",
        help="download selected videos and restore your curated shuffle",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="apply --sync without asking for confirmation",
    )
    args = parser.parse_args()

    if args.yes and not args.sync:
        parser.error("--yes can only be used with --sync.")

    if args.curate:
        print(f"Loading Aerials list{' (pre-Tahoe)' if IS_LEGACY else ''}")
        project_directory = os.path.dirname(os.path.realpath(__file__))
        quoted_project_directory = shlex.quote(project_directory)
        app_path = os.path.join(project_directory, "app.py")
        quoted_app_path = shlex.quote(app_path)
        sync_command = (
            f"sudo {shlex.quote(os.path.join(project_directory, '.venv/bin/python'))} "
            f"{quoted_app_path} --sync"
            if IS_LEGACY
            else f"uv run --project {quoted_project_directory} {quoted_app_path} --sync"
        )
        curation.open_gallery(
            load_manifest(JSON_FILE_PATH),
            sync_command=sync_command,
        )
        return

    # Verify TLS against the OS trust store (macOS Keychain) so downloads work
    # behind corporate/VPN TLS-inspection proxies whose root CA is trusted by
    # the system but not bundled in certifi — without disabling verification.
    truststore.inject_into_ssl()
    check_permissions()
    print(f"Loading Aerials list{' (pre-Tahoe)' if IS_LEGACY else ''}")
    data = load_manifest(JSON_FILE_PATH)
    if args.sync:
        sync_curated_aerials(data, assume_yes=args.yes)
        return

    choose_aerials(data)
    if IS_LEGACY:
        print("Updating Aerials Database")
        update_sql()
        print("Restarting service")
        kill_service()
    else:
        print(
            "Done. On Tahoe, close and reopen System Settings > Wallpaper "
            "(or Screen Saver) for the new aerials to appear."
        )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print(
            "\nInterrupted. Partial downloads were kept and can be resumed.",
            file=sys.stderr,
        )
        raise SystemExit(130) from None
