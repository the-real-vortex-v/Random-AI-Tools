#!/usr/bin/env python3
"""
hug_down.py - Interactive CLI downloader and converter for Hugging Face models.
- For .gguf repositories: downloads single or multi-part split GGUF models (auto-merged
  via llama-gguf-split or built-in pure-Python GGUF merger) plus companion metadata.
- For .safetensors repositories: offers a menu choice to either convert & quantize into
  a standalone .gguf file (via llama.cpp, searching recent GitHub Releases backwards for
  prebuilt llama-quantize binaries if needed) or import directly into Ollama.
"""

import argparse
import importlib
import importlib.util
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
from typing import Any, BinaryIO, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse
import urllib.request
import zipfile

HELP_DESCRIPTION = """\
Interactive CLI tool to download .gguf models (including multi-part split GGUFs
merged automatically) or convert/import .safetensors repositories from Hugging Face
into standalone .gguf files (via llama.cpp) or directly into Ollama.

Examples:
  python fetch_gguf.py
  python fetch_gguf.py https://huggingface.co/bartowski/Llama-3.2-3B-Instruct-GGUF
  python fetch_gguf.py https://hf.co/Qwen/Qwen2.5-7B-Instruct -o D:\\LLM\\Models
  python fetch_gguf.py https://huggingface.co/owner/repo/tree/main

Interactive Controls (available at every prompt):
  <number>   Select menu option by index
  Enter      Accept the default option or path
  b          Go back to the previous wizard step
  h or ?     Open the built-in Help & Quantization Guide without losing progress
  q          Quit the program cleanly

Environment Variables:
  HF_TOKEN       Hugging Face access token (hf_...) used automatically for gated
                 or private repositories and higher rate limits.
  GITHUB_TOKEN   Optional GitHub personal access token used when querying GitHub
                 Releases API for prebuilt llama.cpp binaries (avoids rate limits).
  LLAMA_CPP_DIR  Optional directory path pointing to a local llama.cpp checkout/build
                 (used to locate convert_hf_to_gguf.py, llama-quantize, and llama-gguf-split).
"""

INTERACTIVE_HELP_TEXT = """\
==============================================================================
                           FETCH_GGUF INTERACTIVE HELP
==============================================================================

REPOSITORY MODES:
  1. GGUF Repository (.gguf files found):
     - Step 1: Pick a quantization tier (sorted smallest to largest).
     - Step 2: Pick a specific model file (multi-part split GGUFs are grouped).
     - Step 3: Choose companion files (README, LICENSE, configs, .jinja).
     - Step 4: Confirm destination folder (<out>/<model_name>).
     - Step 5: Review summary and download (auto-merging split shards if needed).

  2. Safetensors Repository (only .safetensors files found):
     - Step 1: Choose target workflow:
               [1] Convert to standalone .gguf via llama.cpp (LM Studio / Strata)
               [2] Import & quantize directly into Ollama (Modelfile + ollama create)
     - Step 2: Select target quantization (e.g., Q4_K_M, Q5_K_M, Q8_0, BF16).
     - Step 3: Choose companion files (GGUF mode) or Ollama model tag (Ollama mode).
     - Step 4: Confirm save / staging folder (<out>/<model_name>).
     - Step 5: Review summary, download safetensors, and convert/import.

AUTOMATIC LLAMA.CPP TOOLING:
  - Missing 'convert_hf_to_gguf.py': offers to shallow-clone llama.cpp and install
    its converter Python requirements automatically.
  - Missing 'llama-quantize': searches recent ggml-org/llama.cpp GitHub Releases
    backwards until it finds the newest build containing prebuilt binaries for your
    OS/CPU, then downloads and extracts them (including required DLLs/shared libs).

SPLIT GGUF MERGING:
  Multi-part GGUF shards cannot simply be byte-concatenated because each shard
  contains its own GGUF header and tensor index. Split GGUFs are merged using
  'llama-gguf-split --merge' when available, or the built-in pure-Python GGUF
  header/KV/tensor merger fallback.

COMMON QUANTIZATION TIERS:
  Q3_K_M / IQ3_M  : Very small footprint; noticeable quality loss on reasoning tasks.
                    Best for tight VRAM/RAM limits.
  Q4_K_M / IQ4_XS : Sweet spot for most users; strong balance between speed, memory
                    usage, and output quality (~4.5-4.8 bits per weight).
  Q5_K_M / Q6_K   : Near-lossless quality relative to FP16 while still saving
                    significant memory over 8-bit or 16-bit weights.
  Q8_0 / BF16     : Maximum fidelity (8-bit integer or 16-bit brain float); largest
                    file sizes and highest memory bandwidth requirements.
  MMPROJ          : Multimodal projector weights (vision/audio encoders); NOT a
                    standalone language model.

KEYBOARD CONTROLS (AT ANY PROMPT):
  [Enter]  Accept default choice / path
  [b]      Go back one step (returns to URL prompt from Step 1)
  [h] [?]  Display this help screen without losing your current step
  [q]      Quit immediately

ENVIRONMENT VARIABLES:
  HF_TOKEN       Access token for gated models (Llama, Gemma, etc.) or private repos.
  GITHUB_TOKEN   Optional GitHub token to raise API limits when fetching llama.cpp.
  LLAMA_CPP_DIR  Path to your local llama.cpp folder for safetensors conversion.
==============================================================================
"""

LLAMA_CPP_RELEASES_LIST_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=25"

QUANT_PATTERN = re.compile(
    r"(?:^|[._-])("
    r"UD-[A-Z0-9_]+|"
    r"IQ[1-4]_[A-Z0-9]+|"
    r"Q[1-8]_[01K](?:_[A-Z0-9]+)?|"
    r"BF16|F16|FP16|F32|FP32|F64|FP64|"
    r"MXFP4(?:_[A-Z0-9]+)?|NVFP4(?:_[A-Z0-9]+)?|"
    r"INT[48]|TQ[12]_[0-9]+"
    r")(?:[._-]|(?=\.gguf$))",
    re.IGNORECASE,
)

SPLIT_SHARD_PATTERN = re.compile(
    r"^(?P<prefix>.+)-(?P<part>\d{5})-of-(?P<total>\d{5})\.gguf$",
    re.IGNORECASE,
)

SAFETENSORS_QUANT_CHOICES: List[Tuple[str, str]] = [
    ("Q4_K_M", "Recommended balanced 4-bit medium (~4.8 bpw; best quality/size ratio)"),
    ("Q5_K_M", "High quality 5-bit medium (~5.7 bpw; near-lossless)"),
    ("Q6_K", "Very high quality 6-bit (~6.6 bpw)"),
    ("Q8_0", "8-bit integer (~8.5 bpw; virtually indistinguishable from FP16)"),
    ("IQ4_XS", "4-bit non-linear quantization (~4.25 bpw; compact)"),
    ("Q3_K_M", "Compact 3-bit medium (~3.9 bpw; for tight VRAM)"),
    ("BF16", "Unquantized 16-bit BFloat16 (full source precision; largest file)"),
    ("F16", "Unquantized 16-bit Float16 (full source precision; largest file)"),
]

MODEL_CORE_FILENAMES = {
    "config.json",
    "generation_config.json",
    "tokenizer.json",
    "tokenizer.model",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "added_tokens.json",
    "vocab.json",
    "vocab.txt",
    "merges.txt",
    "spiece.model",
    "sentencepiece.bpe.model",
    "preprocessor_config.json",
    "processor_config.json",
    "chat_template.json",
    "chat_template.jinja",
    "model.safetensors.index.json",
}

# GGUF binary constants
GGUF_MAGIC = b"GGUF"
GGUF_DEFAULT_ALIGNMENT = 32

# GGUF metadata value type IDs
GGUF_TYPE_UINT8 = 0
GGUF_TYPE_INT8 = 1
GGUF_TYPE_UINT16 = 2
GGUF_TYPE_INT16 = 3
GGUF_TYPE_UINT32 = 4
GGUF_TYPE_INT32 = 5
GGUF_TYPE_FLOAT32 = 6
GGUF_TYPE_BOOL = 7
GGUF_TYPE_STRING = 8
GGUF_TYPE_ARRAY = 9
GGUF_TYPE_UINT64 = 10
GGUF_TYPE_INT64 = 11
GGUF_TYPE_FLOAT64 = 12

_SCALAR_TYPE_STRUCTS: Dict[int, struct.Struct] = {
    GGUF_TYPE_UINT8: struct.Struct("<B"),
    GGUF_TYPE_INT8: struct.Struct("<b"),
    GGUF_TYPE_UINT16: struct.Struct("<H"),
    GGUF_TYPE_INT16: struct.Struct("<h"),
    GGUF_TYPE_UINT32: struct.Struct("<I"),
    GGUF_TYPE_INT32: struct.Struct("<i"),
    GGUF_TYPE_FLOAT32: struct.Struct("<f"),
    GGUF_TYPE_BOOL: struct.Struct("<?"),
    GGUF_TYPE_UINT64: struct.Struct("<Q"),
    GGUF_TYPE_INT64: struct.Struct("<q"),
    GGUF_TYPE_FLOAT64: struct.Struct("<d"),
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="fetch_gguf.py",
        description=HELP_DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "url",
        nargs="?",
        default=None,
        help="Hugging Face model repository URL (prompted interactively if omitted)",
    )
    parser.add_argument(
        "-o",
        "--out",
        default="./models",
        help="Base output directory for downloaded models (default: ./models)",
    )
    parser.add_argument(
        "--pure-python-merge",
        action="store_true",
        help="Force using the built-in pure-Python GGUF split merger instead of llama-gguf-split",
    )
    parser.add_argument(
        "--llama-cpp",
        default=None,
        help="Path to local llama.cpp directory (for convert_hf_to_gguf.py and llama-quantize)",
    )
    return parser.parse_args()


def ensure_huggingface_hub() -> Any:
    """Verify huggingface_hub is installed using stdlib only, offering auto-install."""
    spec = importlib.util.find_spec("huggingface_hub")
    if spec is None:
        print("Missing required dependency: module 'huggingface_hub' (pip package: 'huggingface_hub').")
        while True:
            try:
                answer = input("Would you like to download and install 'huggingface_hub' now? [y/n]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print("\nAborted.")
                sys.exit(1)

            if answer in ("y", "yes"):
                print("Installing huggingface_hub...")
                try:
                    subprocess.check_call(
                        [sys.executable, "-m", "pip", "install", "-U", "huggingface_hub"]
                    )
                except subprocess.CalledProcessError as exc:
                    print(f"Error: pip installation failed with exit code {exc.returncode}.")
                    sys.exit(1)
                importlib.invalidate_caches()
                if importlib.util.find_spec("huggingface_hub") is None:
                    print("Error: 'huggingface_hub' was installed but cannot be located by Python.")
                    sys.exit(1)
                break
            elif answer in ("n", "no"):
                print("Cannot proceed without 'huggingface_hub'. Exiting cleanly.")
                sys.exit(0)
            else:
                print("Please enter 'y' or 'n'.")

    try:
        return importlib.import_module("huggingface_hub")
    except Exception as exc:
        print(f"Error importing 'huggingface_hub': {exc}")
        sys.exit(1)


# =============================================================================
# External Tool Discovery & Prebuilt llama.cpp Release Downloader
# =============================================================================

def _candidate_llama_dirs(explicit_dir: Optional[str] = None) -> List[Path]:
    dirs: List[Path] = []
    if explicit_dir:
        dirs.append(Path(os.path.expanduser(explicit_dir)).resolve())
    env_dir = os.environ.get("LLAMA_CPP_DIR")
    if env_dir:
        dirs.append(Path(os.path.expanduser(env_dir)).resolve())

    cwd = Path.cwd()
    script_dir = Path(__file__).resolve().parent
    for base in (cwd, script_dir):
        dirs.append(base / "llama.cpp")
        dirs.append(base / "llama.cpp" / "bin")
        dirs.append(base / "llama.cpp" / "build" / "bin")
        dirs.append(base / "llama.cpp" / "build" / "bin" / "Release")
        dirs.append(base)
    return dirs


def find_executable_in_paths(names: List[str], extra_dirs: List[Path]) -> Optional[Path]:
    scripts_dir = Path(sys.executable).resolve().parent
    search_dirs = [scripts_dir] + extra_dirs
    for directory in search_dirs:
        if not directory.is_dir():
            continue
        for name in names:
            cand = directory / name
            if cand.is_file():
                return cand.resolve()
    for name in names:
        found = shutil.which(name)
        if found:
            return Path(found).resolve()
    return None


def find_gguf_split_tool(explicit_llama_dir: Optional[str] = None) -> Optional[List[str]]:
    names = ["llama-gguf-split.exe", "gguf-split.exe", "llama-gguf-split", "gguf-split"] if os.name == "nt" else ["llama-gguf-split", "gguf-split"]
    found = find_executable_in_paths(names, _candidate_llama_dirs(explicit_llama_dir))
    return [str(found)] if found else None


def find_convert_script(explicit_llama_dir: Optional[str] = None) -> Optional[Path]:
    return find_executable_in_paths(
        ["convert_hf_to_gguf.py", "convert-hf-to-gguf.py"],
        _candidate_llama_dirs(explicit_llama_dir),
    )


def find_llama_quantize(explicit_llama_dir: Optional[str] = None) -> Optional[Path]:
    names = ["llama-quantize.exe", "quantize.exe", "llama-quantize", "quantize"] if os.name == "nt" else ["llama-quantize", "quantize"]
    return find_executable_in_paths(names, _candidate_llama_dirs(explicit_llama_dir))


def find_ollama_binary() -> Optional[Path]:
    names = ["ollama.exe", "ollama"] if os.name == "nt" else ["ollama"]
    extra: List[Path] = []
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            extra.append(Path(local_app) / "Programs" / "Ollama")
    return find_executable_in_paths(names, extra)


def _match_platform_release_asset(assets: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    Return the matching CPU prebuilt llama.cpp release archive from a single release's
    asset list, or None if that release has no matching binary archive yet.
    """
    if not assets:
        return None

    sys_name = platform.system().lower()
    machine = platform.machine().lower()
    is_arm = any(tok in machine for tok in ("arm64", "aarch64"))

    if sys_name == "windows":
        arch_tok = "arm64" if is_arm else "x64"
        preferred_patterns = [
            rf"bin-win-cpu-{arch_tok}\.(zip|tar\.gz)$",
            rf"bin-win-vulkan-{arch_tok}\.(zip|tar\.gz)$",
            rf"bin-win-.*-{arch_tok}\.(zip|tar\.gz)$",
        ]
    elif sys_name == "darwin":
        arch_tok = "arm64" if is_arm else "x64"
        preferred_patterns = [
            rf"bin-macos-{arch_tok}\.(zip|tar\.gz)$",
            rf"bin-macos-.*-{arch_tok}\.(zip|tar\.gz)$",
        ]
    elif sys_name == "linux":
        arch_tok = "arm64" if is_arm else "x64"
        preferred_patterns = [
            rf"bin-ubuntu-{arch_tok}\.(zip|tar\.gz)$",
            rf"bin-ubuntu-cpu-{arch_tok}\.(zip|tar\.gz)$",
            rf"bin-linux-{arch_tok}\.(zip|tar\.gz)$",
            rf"bin-(ubuntu|linux)-.*-{arch_tok}\.(zip|tar\.gz)$",
        ]
    else:
        raise RuntimeError(f"Unsupported OS '{platform.system()}' for automatic prebuilt binary lookup.")

    for pat in preferred_patterns:
        regex = re.compile(pat, re.IGNORECASE)
        for asset in assets:
            name = asset.get("name", "")
            if "cudart" in name.lower():
                continue
            if regex.search(name):
                return asset

    return None


def _find_newest_release_with_binary(releases: List[Dict[str, Any]]) -> Tuple[str, Dict[str, Any]]:
    """
    Iterate backwards through recent GitHub releases (newest first) until finding
    the first non-draft release that has a matching prebuilt platform binary asset.
    """
    skipped_tags: List[str] = []
    for rel in releases:
        if rel.get("draft"):
            continue
        tag_name = rel.get("tag_name") or rel.get("name") or "unknown"
        assets = rel.get("assets") or []
        matched = _match_platform_release_asset(assets)
        if matched is not None:
            if skipped_tags:
                print(
                    f"Skipped {len(skipped_tags)} newer release(s) without prebuilt binaries "
                    f"({', '.join(skipped_tags)})."
                )
            return tag_name, matched
        skipped_tags.append(tag_name)

    raise RuntimeError(
        f"Checked {len(releases)} recent ggml-org/llama.cpp releases, but none contained a matching "
        f"prebuilt binary archive for {platform.system()} ({platform.machine()})."
    )


def _download_with_progress(url: str, dest_path: Path, expected_size: Optional[int] = None) -> None:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "fetch_gguf.py (urllib)"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp, dest_path.open("wb") as out_f:
        total = expected_size
        if total is None:
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit():
                total = int(cl)

        downloaded = 0
        chunk_size = 1024 * 256
        last_pct = -1
        while True:
            chunk = resp.read(chunk_size)
            if not chunk:
                break
            out_f.write(chunk)
            downloaded += len(chunk)
            if total and total > 0:
                pct = int((downloaded * 100) / total)
                if pct != last_pct and (pct % 5 == 0 or pct == 100):
                    print(
                        f"\r  Downloading: {pct:3d}% ({format_size(downloaded)} / {format_size(total)})",
                        end="",
                        flush=True,
                    )
                    last_pct = pct
            else:
                print(f"\r  Downloading: {format_size(downloaded)}", end="", flush=True)
        print()


def _safe_extract_archive(archive_path: Path, extract_dir: Path) -> None:
    """Safely extract .zip or .tar.gz / .tgz release archives without path traversal."""
    extract_root = extract_dir.resolve()
    name_lower = archive_path.name.lower()

    if name_lower.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            for member in zf.infolist():
                target = (extract_root / member.filename).resolve()
                if not str(target).startswith(str(extract_root)):
                    raise RuntimeError(f"Unsafe path in zip archive: {member.filename}")
            zf.extractall(extract_root)
    elif name_lower.endswith((".tar.gz", ".tgz")):
        with tarfile.open(archive_path, "r:gz") as tf:
            for member in tf.getmembers():
                target = (extract_root / member.name).resolve()
                if not str(target).startswith(str(extract_root)):
                    raise RuntimeError(f"Unsafe path in tar archive: {member.name}")
            tf.extractall(extract_root)
    else:
        raise RuntimeError(f"Unsupported archive format: {archive_path.name}")


def download_prebuilt_llama_cpp_binaries(target_bin_dir: Path) -> Path:
    """
    Query recent ggml-org/llama.cpp releases from GitHub (newest first), walk backwards
    past any source-only or in-progress CI tags until finding a release with prebuilt
    binaries, download and extract them into target_bin_dir, and return llama-quantize(.exe).
    """
    print("\nSearching recent ggml-org/llama.cpp releases for prebuilt binaries...")
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "fetch_gguf.py (urllib)",
    }
    gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    req = urllib.request.Request(LLAMA_CPP_RELEASES_LIST_API, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            releases_list = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        raise RuntimeError(f"Failed to query GitHub Releases API: {exc}") from exc

    if not isinstance(releases_list, list) or not releases_list:
        raise RuntimeError("GitHub Releases API returned an empty release list.")

    tag_name, asset = _find_newest_release_with_binary(releases_list)

    asset_name = asset["name"]
    download_url = asset["browser_download_url"]
    asset_size = asset.get("size")

    target_bin_dir.mkdir(parents=True, exist_ok=True)
    archive_path = target_bin_dir / asset_name
    staging_extract = target_bin_dir / ".extract_tmp"
    shutil.rmtree(staging_extract, ignore_errors=True)
    staging_extract.mkdir(parents=True, exist_ok=True)

    print(f"Selected release {tag_name} -> {asset_name} ({format_size(asset_size)})")
    try:
        _download_with_progress(download_url, archive_path, expected_size=asset_size)
        print(f"Extracting {asset_name} into {target_bin_dir.resolve()}...")
        _safe_extract_archive(archive_path, staging_extract)

        # Flatten files from any subfolder inside the archive into target_bin_dir
        # so llama-quantize and all its .dll/.so/.dylib dependencies live side-by-side.
        for root, _, files in os.walk(staging_extract):
            root_path = Path(root)
            for fname in files:
                src_file = root_path / fname
                dst_file = target_bin_dir / fname
                if dst_file.exists():
                    dst_file.unlink()
                shutil.move(str(src_file), str(dst_file))
                if os.name != "nt":
                    cur_mode = dst_file.stat().st_mode
                    dst_file.chmod(cur_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    finally:
        shutil.rmtree(staging_extract, ignore_errors=True)
        if archive_path.exists():
            archive_path.unlink()

    quant_names = ["llama-quantize.exe", "quantize.exe"] if os.name == "nt" else ["llama-quantize", "quantize"]
    for qname in quant_names:
        cand = target_bin_dir / qname
        if cand.is_file():
            print(f"Installed prebuilt binary -> {cand.resolve()}")
            return cand.resolve()

    raise RuntimeError(
        f"Extracted '{asset_name}', but could not locate llama-quantize inside '{target_bin_dir}'."
    )


def ensure_llama_cpp_tools(
    need_quantize: bool,
    explicit_llama_dir: Optional[str] = None,
) -> Tuple[Path, Optional[Path]]:
    """
    Locate convert_hf_to_gguf.py (and llama-quantize if need_quantize is True).
    - Offers to shallow-clone llama.cpp if convert_hf_to_gguf.py is missing.
    - Offers to automatically download & extract prebuilt llama.cpp release binaries
      (searching recent releases backwards for Windows, Linux, or macOS) if missing.
    """
    convert_script = find_convert_script(explicit_llama_dir)
    quantize_bin = find_llama_quantize(explicit_llama_dir) if need_quantize else None

    if convert_script is None:
        print("\n'convert_hf_to_gguf.py' (from llama.cpp) was not found automatically.")
        print("Options:")
        print("  [1] Clone llama.cpp into ./llama.cpp and install converter Python requirements")
        print("  [2] Enter path to an existing llama.cpp folder or convert_hf_to_gguf.py")
        print("  [q] Quit")

        while convert_script is None:
            try:
                choice = input("Select option [1/2/q] (or paste path directly): ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nExiting.")
                sys.exit(0)

            low = choice.lower()
            if low in ("q", "quit"):
                print("Exiting.")
                sys.exit(0)
            if choice == "":
                print("Please enter 1, 2, a valid path, or 'q' to quit.")
                continue

            if choice == "1":
                target_clone = Path.cwd() / "llama.cpp"
                if not target_clone.exists():
                    print(f"Cloning https://github.com/ggml-org/llama.cpp into {target_clone}...")
                    try:
                        subprocess.check_call(
                            ["git", "clone", "--depth", "1", "https://github.com/ggml-org/llama.cpp", str(target_clone)]
                        )
                    except Exception as exc:
                        print(f"Error cloning llama.cpp: {exc}")
                        sys.exit(1)

                req_file = target_clone / "requirements" / "requirements-convert_hf_to_gguf.txt"
                if req_file.is_file():
                    print("Installing llama.cpp converter Python dependencies...")
                    try:
                        subprocess.check_call([sys.executable, "-m", "pip", "install", "-r", str(req_file)])
                    except subprocess.CalledProcessError as exc:
                        print(f"Error installing converter dependencies (exit code {exc.returncode}).")
                        sys.exit(1)

                convert_script = find_convert_script(str(target_clone))
                if convert_script is None:
                    print("Error: Cloned llama.cpp, but convert_hf_to_gguf.py was not found.")
                    sys.exit(1)
                if need_quantize and quantize_bin is None:
                    quantize_bin = find_llama_quantize(str(target_clone))
                break

            if choice == "2":
                try:
                    path_str = input("Enter path to llama.cpp folder or convert_hf_to_gguf.py: ").strip()
                except (EOFError, KeyboardInterrupt):
                    print("\nExiting.")
                    sys.exit(0)
                if not path_str:
                    continue
            else:
                path_str = choice

            path_obj = Path(os.path.expanduser(path_str.strip('"'))).resolve()
            if path_obj.is_file() and path_obj.name.endswith(".py"):
                convert_script = path_obj
                if need_quantize and quantize_bin is None:
                    quantize_bin = find_llama_quantize(str(path_obj.parent))
            elif path_obj.is_dir():
                convert_script = find_convert_script(str(path_obj))
                if need_quantize and quantize_bin is None:
                    quantize_bin = find_llama_quantize(str(path_obj))
                if convert_script is None:
                    print(f"Could not find convert_hf_to_gguf.py inside '{path_obj}'.")
            else:
                print(f"Path not found: '{path_obj}'")

    if need_quantize and quantize_bin is None:
        default_bin_dir = (
            (Path(os.path.expanduser(explicit_llama_dir)).resolve() / "bin")
            if explicit_llama_dir
            else (Path.cwd() / "llama.cpp" / "bin")
        )
        print("\n'llama-quantize' binary was not found automatically.")
        print("Compressing the 16-bit GGUF to your chosen quantization requires 'llama-quantize'.")
        print("Options:")
        print(f"  [1] Auto-download & extract prebuilt llama.cpp release into {default_bin_dir} (default)")
        print("  [2] Enter path to an existing llama-quantize executable or folder")
        print("  [3] Skip quantization and keep unquantized 16-bit (BF16/F16) GGUF")
        print("  [q] Quit")

        while quantize_bin is None:
            try:
                raw = input("Select option [1/2/3/q] (or paste path directly) [default: 1]: ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nExiting.")
                sys.exit(0)

            low = raw.lower()
            if low in ("q", "quit"):
                print("Exiting.")
                sys.exit(0)
            if low in ("3", "skip"):
                return convert_script, None

            if raw in ("", "1"):
                try:
                    quantize_bin = download_prebuilt_llama_cpp_binaries(default_bin_dir)
                    break
                except Exception as exc:
                    print(f"\nAutomatic prebuilt download failed: {exc}")
                    print("You can provide a local path manually or choose option [3] to skip quantization.")
                    continue

            if raw == "2":
                try:
                    path_str = input("Enter path to llama-quantize executable or folder: ").strip()
                except (EOFError, KeyboardInterrupt):
                    print("\nExiting.")
                    sys.exit(0)
                if not path_str:
                    continue
            else:
                path_str = raw

            cand = Path(os.path.expanduser(path_str.strip('"'))).resolve()
            if cand.is_dir():
                found = find_llama_quantize(str(cand))
                if found:
                    quantize_bin = found
                    break
                print(f"Could not locate llama-quantize inside directory '{cand}'.")
            elif cand.is_file():
                quantize_bin = cand
                break
            else:
                print(f"Path not found: '{cand}'.")

    return convert_script, quantize_bin


def ensure_ollama_binary() -> Path:
    ollama_bin = find_ollama_binary()
    if ollama_bin is not None:
        return ollama_bin

    print("\n'ollama' executable was not found on PATH.")
    while True:
        try:
            raw = input("Enter full path to 'ollama' executable (or 'q' to quit): ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting.")
            sys.exit(0)

        if raw.lower() in ("q", "quit"):
            print("Exiting.")
            sys.exit(0)
        if not raw:
            continue
        cand = Path(os.path.expanduser(raw.strip('"'))).resolve()
        if cand.is_file():
            return cand
        print(f"File not found: '{cand}'")


# =============================================================================
# Pure-Python GGUF Split Merger Implementation
# =============================================================================

def _align_up(offset: int, alignment: int) -> int:
    if alignment <= 1:
        return offset
    rem = offset % alignment
    return offset if rem == 0 else offset + (alignment - rem)


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise ValueError(f"Unexpected EOF while reading GGUF structure (expected {size} bytes, got {len(data)}).")
    return data


def _read_gguf_string(stream: BinaryIO, raw_chunks: Optional[List[bytes]] = None) -> str:
    len_bytes = _read_exact(stream, 8)
    (str_len,) = struct.unpack("<Q", len_bytes)
    str_bytes = _read_exact(stream, str_len)
    if raw_chunks is not None:
        raw_chunks.append(len_bytes)
        raw_chunks.append(str_bytes)
    return str_bytes.decode("utf-8", errors="replace")


def _read_gguf_value(
    stream: BinaryIO,
    value_type: int,
    raw_chunks: Optional[List[bytes]] = None,
) -> Any:
    if value_type in _SCALAR_TYPE_STRUCTS:
        st = _SCALAR_TYPE_STRUCTS[value_type]
        buf = _read_exact(stream, st.size)
        if raw_chunks is not None:
            raw_chunks.append(buf)
        return st.unpack(buf)[0]

    if value_type == GGUF_TYPE_STRING:
        return _read_gguf_string(stream, raw_chunks=raw_chunks)

    if value_type == GGUF_TYPE_ARRAY:
        header_buf = _read_exact(stream, 12)
        elem_type, count = struct.unpack("<IQ", header_buf)
        if raw_chunks is not None:
            raw_chunks.append(header_buf)
        items = []
        for _ in range(count):
            items.append(_read_gguf_value(stream, elem_type, raw_chunks=raw_chunks))
        return items

    raise ValueError(f"Unsupported GGUF metadata value type ID: {value_type}")


def _parse_gguf_shard(shard_path: Path, keep_metadata_bytes: bool) -> Dict[str, Any]:
    """
    Parse a GGUF shard's header, metadata KV pairs, and tensor info descriptors.
    When keep_metadata_bytes=True (for shard 0), preserves serialized KV bytes for all
    non-split metadata keys so they can be written verbatim into the merged header.
    """
    file_size = shard_path.stat().st_size
    with shard_path.open("rb") as f:
        magic = _read_exact(f, 4)
        if magic != GGUF_MAGIC:
            raise ValueError(f"Invalid GGUF magic bytes in '{shard_path.name}': {magic!r}")

        (version,) = struct.unpack("<I", _read_exact(f, 4))
        if version == 1:
            tensor_count, kv_count = struct.unpack("<II", _read_exact(f, 8))
        elif version in (2, 3):
            tensor_count, kv_count = struct.unpack("<QQ", _read_exact(f, 16))
        else:
            raise ValueError(f"Unsupported GGUF version {version} in '{shard_path.name}'.")

        alignment = GGUF_DEFAULT_ALIGNMENT
        kept_kv_chunks: List[bytes] = []
        kept_kv_count = 0

        for _ in range(kv_count):
            kv_raw: Optional[List[bytes]] = [] if keep_metadata_bytes else None
            key = _read_gguf_string(f, raw_chunks=kv_raw)
            vtype_bytes = _read_exact(f, 4)
            (vtype,) = struct.unpack("<I", vtype_bytes)
            if kv_raw is not None:
                kv_raw.append(vtype_bytes)

            val = _read_gguf_value(f, vtype, raw_chunks=kv_raw)

            if key == "general.alignment" and isinstance(val, int) and val > 0:
                alignment = val

            if keep_metadata_bytes and not key.startswith("split."):
                kept_kv_chunks.extend(kv_raw or [])
                kept_kv_count += 1

        tensors: List[Dict[str, Any]] = []
        for _ in range(tensor_count):
            name_len_bytes = _read_exact(f, 8)
            (name_len,) = struct.unpack("<Q", name_len_bytes)
            name_bytes = _read_exact(f, name_len)
            name = name_bytes.decode("utf-8", errors="replace")

            ndims_bytes = _read_exact(f, 4)
            (n_dims,) = struct.unpack("<I", ndims_bytes)
            dims_bytes = _read_exact(f, 8 * n_dims)
            ggml_type_bytes = _read_exact(f, 4)
            (rel_offset,) = struct.unpack("<Q", _read_exact(f, 8))

            info_prefix = name_len_bytes + name_bytes + ndims_bytes + dims_bytes + ggml_type_bytes
            tensors.append(
                {
                    "name": name,
                    "rel_offset": rel_offset,
                    "info_prefix": info_prefix,
                }
            )

        header_end_pos = f.tell()
        data_start = _align_up(header_end_pos, alignment)

    sorted_by_offset = sorted(tensors, key=lambda t: t["rel_offset"])
    total_data_bytes = max(0, file_size - data_start)
    for idx, t in enumerate(sorted_by_offset):
        start_rel = t["rel_offset"]
        if idx + 1 < len(sorted_by_offset):
            end_rel = sorted_by_offset[idx + 1]["rel_offset"]
        else:
            end_rel = total_data_bytes
        if end_rel < start_rel:
            raise ValueError(
                f"Corrupt tensor offset ordering in '{shard_path.name}' at tensor '{t['name']}'."
            )
        t["byte_size"] = end_rel - start_rel
        t["abs_file_offset"] = data_start + start_rel

    return {
        "path": shard_path,
        "version": version,
        "alignment": alignment,
        "kept_kv_count": kept_kv_count,
        "kept_kv_bytes": b"".join(kept_kv_chunks) if keep_metadata_bytes else b"",
        "tensors": tensors,
    }


def _copy_file_range(src: BinaryIO, dst: BinaryIO, byte_count: int, chunk_size: int = 8 * 1024 * 1024) -> None:
    remaining = byte_count
    while remaining > 0:
        to_read = min(chunk_size, remaining)
        buf = src.read(to_read)
        if not buf:
            raise ValueError(f"Unexpected EOF while copying tensor data ({remaining} bytes remaining).")
        dst.write(buf)
        remaining -= len(buf)


def merge_split_gguf_python(shard_paths: List[Path], merged_output_path: Path) -> None:
    """Pure-Python GGUF split merger."""
    if not shard_paths:
        raise ValueError("No shard files provided for merging.")

    print(f"Parsing GGUF headers and tensor tables across {len(shard_paths)} shard(s)...")
    parsed_shards: List[Dict[str, Any]] = []
    for idx, sp in enumerate(shard_paths):
        parsed_shards.append(_parse_gguf_shard(sp, keep_metadata_bytes=(idx == 0)))

    primary = parsed_shards[0]
    version = primary["version"]
    alignment = primary["alignment"]

    seen_names = set()
    unified_tensors: List[Dict[str, Any]] = []
    running_data_offset = 0

    for shard_idx, pshard in enumerate(parsed_shards):
        running_data_offset = _align_up(running_data_offset, alignment)
        shard_base_offset = running_data_offset

        for t in pshard["tensors"]:
            if t["name"] in seen_names:
                raise ValueError(f"Duplicate tensor '{t['name']}' encountered across GGUF shards.")
            seen_names.add(t["name"])

            new_rel_offset = shard_base_offset + t["rel_offset"]
            unified_tensors.append(
                {
                    "shard_idx": shard_idx,
                    "src_abs_offset": t["abs_file_offset"],
                    "byte_size": t["byte_size"],
                    "new_rel_offset": new_rel_offset,
                    "info_prefix": t["info_prefix"],
                }
            )

        shard_span = sum(t["byte_size"] for t in pshard["tensors"])
        running_data_offset = shard_base_offset + shard_span

    total_tensors = len(unified_tensors)
    kept_kv_count = primary["kept_kv_count"]

    header_buf = io.BytesIO()
    header_buf.write(GGUF_MAGIC)
    header_buf.write(struct.pack("<I", version))
    if version == 1:
        header_buf.write(struct.pack("<II", total_tensors, kept_kv_count))
    else:
        header_buf.write(struct.pack("<QQ", total_tensors, kept_kv_count))

    header_buf.write(primary["kept_kv_bytes"])

    for ut in unified_tensors:
        header_buf.write(ut["info_prefix"])
        header_buf.write(struct.pack("<Q", ut["new_rel_offset"]))

    raw_header = header_buf.getvalue()
    aligned_data_start = _align_up(len(raw_header), alignment)
    initial_padding = aligned_data_start - len(raw_header)

    print(
        f"Writing merged GGUF ({total_tensors} tensors, {kept_kv_count} metadata keys, "
        f"alignment={alignment}B)..."
    )

    with merged_output_path.open("wb") as out_f:
        out_f.write(raw_header)
        if initial_padding > 0:
            out_f.write(b"\x00" * initial_padding)

        for shard_idx, pshard in enumerate(parsed_shards):
            shard_tensors = [ut for ut in unified_tensors if ut["shard_idx"] == shard_idx]
            if not shard_tensors:
                continue

            shard_tensors.sort(key=lambda item: item["new_rel_offset"])
            print(f"  [{shard_idx + 1}/{len(parsed_shards)}] Merging tensor payloads from {pshard['path'].name}...")

            with pshard["path"].open("rb") as src_f:
                for ut in shard_tensors:
                    target_file_pos = aligned_data_start + ut["new_rel_offset"]
                    cur_pos = out_f.tell()
                    if target_file_pos > cur_pos:
                        out_f.write(b"\x00" * (target_file_pos - cur_pos))
                    elif target_file_pos < cur_pos:
                        raise ValueError("Internal offset overlap detected while writing merged GGUF.")

                    src_f.seek(ut["src_abs_offset"])
                    _copy_file_range(src_f, out_f, ut["byte_size"])


# =============================================================================
# CLI Helpers & Repository Inspection
# =============================================================================

def show_help_screen() -> None:
    print()
    print(INTERACTIVE_HELP_TEXT)
    try:
        input("Press Enter to return...")
    except (EOFError, KeyboardInterrupt):
        print("\nExiting.")
        sys.exit(0)
    print()


def format_size(num_bytes: Optional[int]) -> str:
    if num_bytes is None or num_bytes < 0:
        return "Unknown size"
    if num_bytes < 1024:
        return f"{num_bytes} B"
    kb = num_bytes / 1024.0
    if kb < 1024:
        return f"{kb:.1f} KB"
    mb = kb / 1024.0
    if mb < 1024:
        return f"{mb:.2f} MB"
    gb = mb / 1024.0
    return f"{gb:.2f} GB"


def parse_hf_url(raw_url: str) -> Tuple[str, str, str, Optional[str]]:
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError("URL cannot be empty.")

    if "://" not in cleaned:
        cleaned = "https://" + cleaned

    parsed = urlparse(cleaned)
    host = (parsed.netloc or "").lower()
    if host not in ("huggingface.co", "www.huggingface.co", "hf.co"):
        raise ValueError(
            f"Unsupported host '{host}'. Expected huggingface.co, www.huggingface.co, or hf.co."
        )

    parts = [unquote(p) for p in parsed.path.strip("/").split("/") if p]
    if len(parts) < 2:
        raise ValueError(
            "URL must include both owner and model name (e.g., https://huggingface.co/owner/model)."
        )

    if parts[0] in ("models", "datasets", "spaces"):
        if parts[0] != "models":
            raise ValueError(f"Unsupported repository type '/{parts[0]}/'. Expected a model repository.")
        parts = parts[1:]
        if len(parts) < 2:
            raise ValueError("URL must include both owner and model name.")

    owner = parts[0]
    model_name = parts[1]
    repo_id = f"{owner}/{model_name}"
    revision: Optional[str] = None

    if len(parts) >= 4 and parts[2] in ("tree", "blob", "resolve"):
        revision = parts[3]

    return owner, model_name, repo_id, revision


def extract_quant_label(filename: str) -> str:
    base = os.path.basename(filename)
    if "mmproj" in base.lower():
        return "MMPROJ"

    matches = QUANT_PATTERN.findall(base)
    if matches:
        return matches[-1].upper()

    return "OTHER"


def is_companion_file(path: str) -> bool:
    if "/" in path or "\\" in path:
        return False
    lower = path.lower()
    if lower.endswith((".gguf", ".safetensors")):
        return False
    if lower in ("readme", "readme.md", "notice", "notice.md", "notice.txt"):
        return True
    if lower.startswith("license"):
        return True
    if lower.endswith((".json", ".txt", ".jinja")):
        return True
    return False


def is_safetensors_required_file(path: str) -> bool:
    if "/" in path or "\\" in path:
        return False
    lower = path.lower()
    if lower.endswith(".safetensors"):
        return True
    if lower in MODEL_CORE_FILENAMES:
        return True
    if lower.endswith(".jinja"):
        return True
    return False


def consolidate_gguf_entries(raw_gguf_files: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    split_buckets: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
    consolidated: List[Dict[str, Any]] = []

    for item in raw_gguf_files:
        path = item["path"]
        match = SPLIT_SHARD_PATTERN.match(path)
        if match:
            prefix = match.group("prefix")
            part_num = int(match.group("part"))
            total_parts = int(match.group("total"))
            key = (prefix, total_parts)
            split_buckets.setdefault(key, []).append(
                {
                    "path": path,
                    "size": item["size"],
                    "part": part_num,
                    "total": total_parts,
                }
            )
        else:
            consolidated.append(
                {
                    "display_name": os.path.basename(path),
                    "quant": extract_quant_label(path),
                    "size": item["size"],
                    "is_split": False,
                    "shards": [{"path": path, "size": item["size"], "part": 1}],
                }
            )

    for (prefix, total_parts), shards in split_buckets.items():
        shards.sort(key=lambda s: s["part"])
        merged_filename = f"{os.path.basename(prefix)}.gguf"
        quant_label = extract_quant_label(merged_filename)
        all_sizes_known = all(s["size"] is not None for s in shards)
        total_size = sum(s["size"] for s in shards) if all_sizes_known else None
        consolidated.append(
            {
                "display_name": merged_filename,
                "quant": quant_label,
                "size": total_size,
                "is_split": True,
                "expected_parts": total_parts,
                "shards": shards,
            }
        )

    return consolidated


def fetch_repo_files(
    hf_hub: Any,
    repo_id: str,
    revision: Optional[str],
    token: Optional[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    api = hf_hub.HfApi(token=token)
    try:
        info = api.model_info(repo_id=repo_id, revision=revision, files_metadata=True)
    except Exception as exc:
        raise RuntimeError(f"Failed to inspect repository '{repo_id}': {exc}") from exc

    siblings = getattr(info, "siblings", None) or []
    raw_gguf_files: List[Dict[str, Any]] = []
    safetensors_shards: List[Dict[str, Any]] = []
    safetensors_core_files: List[Dict[str, Any]] = []
    companion_files: List[Dict[str, Any]] = []

    for item in siblings:
        rfilename = getattr(item, "rfilename", "")
        if not rfilename:
            continue
        size = getattr(item, "size", None)
        if size is None:
            lfs = getattr(item, "lfs", None)
            if isinstance(lfs, dict):
                size = lfs.get("size")
            elif lfs is not None:
                size = getattr(lfs, "size", None)

        entry = {"path": rfilename, "size": size}
        lower = rfilename.lower()

        if lower.endswith(".gguf"):
            raw_gguf_files.append(entry)
        elif "/" not in rfilename and "\\" not in rfilename and lower.endswith(".safetensors"):
            safetensors_shards.append(entry)
            safetensors_core_files.append(entry)
        elif is_safetensors_required_file(rfilename):
            safetensors_core_files.append(entry)

        if is_companion_file(rfilename):
            companion_files.append(entry)

    gguf_entries = consolidate_gguf_entries(raw_gguf_files)
    safetensors_shards.sort(key=lambda x: x["path"].lower())
    safetensors_core_files.sort(key=lambda x: x["path"].lower())
    companion_files.sort(key=lambda x: x["path"].lower())
    return gguf_entries, safetensors_shards, safetensors_core_files, companion_files


def group_and_sort_ggufs(gguf_entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    groups_map: Dict[str, List[Dict[str, Any]]] = {}
    for entry in gguf_entries:
        q = entry["quant"]
        groups_map.setdefault(q, []).append(entry)

    groups: List[Dict[str, Any]] = []
    for quant, entries in groups_map.items():
        entries_sorted = sorted(
            entries,
            key=lambda item: (
                item["size"] if item["size"] is not None else float("inf"),
                item["display_name"].lower(),
            ),
        )
        known_sizes = [item["size"] for item in entries_sorted if item["size"] is not None]
        min_size = min(known_sizes) if known_sizes else float("inf")
        max_size = max(known_sizes) if known_sizes else float("inf")
        groups.append(
            {
                "quant": quant,
                "entries": entries_sorted,
                "min_size": min_size,
                "max_size": max_size,
            }
        )

    def sort_key(grp: Dict[str, Any]) -> Tuple[int, float, str]:
        q = grp["quant"]
        if q == "MMPROJ":
            tier = 1
        elif q == "OTHER":
            tier = 2
        else:
            tier = 0
        return (tier, grp["min_size"], q)

    groups.sort(key=sort_key)
    return groups


def prompt_url_interactive(initial_url: Optional[str]) -> Tuple[str, str, str, Optional[str]]:
    url_candidate = initial_url
    while True:
        if not url_candidate:
            try:
                raw = input("Enter Hugging Face repo URL (or [h]elp, [q]uit): ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nExiting.")
                sys.exit(0)

            low = raw.lower()
            if low in ("q", "quit"):
                print("Exiting.")
                sys.exit(0)
            if low in ("h", "?"):
                show_help_screen()
                continue
            if low == "b":
                print("Already at the initial URL prompt.")
                continue
            url_candidate = raw

        try:
            return parse_hf_url(url_candidate)
        except ValueError as exc:
            print(f"Invalid URL: {exc}")
            url_candidate = None


def prompt_choice(
    prompt_label: str,
    max_index: int,
    default_index: Optional[int] = 1,
    allow_back: bool = True,
) -> Tuple[str, Optional[int]]:
    while True:
        default_hint = f" [default: {default_index}]" if default_index is not None else ""
        try:
            raw = input(f"{prompt_label}{default_hint}: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting.")
            return ("quit", None)

        low = raw.lower()
        if low in ("q", "quit"):
            return ("quit", None)
        if low in ("h", "?"):
            show_help_screen()
            continue
        if low == "b":
            if allow_back:
                return ("back", None)
            print("Cannot go back further from here.")
            continue
        if raw == "" and default_index is not None:
            return ("select", default_index)
        if raw.isdigit():
            val = int(raw)
            if 1 <= val <= max_index:
                return ("select", val)

        print(f"Invalid choice. Enter a number between 1 and {max_index}, [b]ack, [h]elp, or [q]uit.")


def sanitize_ollama_tag(model_name: str, quant_label: str) -> str:
    base = re.sub(r"[^a-zA-Z0-9._-]+", "-", model_name.strip()).strip("-").lower()
    if not base:
        base = "hf-model"
    tag = quant_label.lower()
    return f"{base}:{tag}"


# =============================================================================
# Wizard Flows (GGUF Flow & Safetensors Flow)
# =============================================================================

def run_gguf_wizard(
    hf_hub: Any,
    repo_id: str,
    model_name: str,
    revision: Optional[str],
    rev_display: str,
    token: Optional[str],
    base_out_dir: str,
    gguf_entries: List[Dict[str, Any]],
    companion_files: List[Dict[str, Any]],
    force_pure_python_merge: bool,
    explicit_llama_dir: Optional[str],
) -> bool:
    quant_groups = group_and_sort_ggufs(gguf_entries)

    step = 1
    selected_group_idx: int = 0
    selected_entry_idx: int = 0
    skipped_step2: bool = False
    companion_mode: int = 1
    dest_dir: Path = Path(base_out_dir) / model_name

    while True:
        if step == 1:
            print("\n--- Step 1 of 5: Select Quantization ---")
            default_q_idx = 1
            for idx, grp in enumerate(quant_groups, start=1):
                if grp["quant"] == "Q4_K_M":
                    default_q_idx = idx
                    break

            for idx, grp in enumerate(quant_groups, start=1):
                count = len(grp["entries"])
                count_str = f"{count} model" if count == 1 else f"{count} models"
                if grp["min_size"] == float("inf"):
                    size_str = "Unknown size"
                elif count == 1 or grp["min_size"] == grp["max_size"]:
                    size_str = format_size(int(grp["min_size"]))
                else:
                    size_str = f"{format_size(int(grp['min_size']))} - {format_size(int(grp['max_size']))}"
                has_split = any(e["is_split"] for e in grp["entries"])
                split_tag = " [split-merged]" if has_split else ""
                marker = " (recommended)" if grp["quant"] == "Q4_K_M" else ""
                print(f"  [{idx}] {grp['quant']:<14} | {size_str:<21} | {count_str}{split_tag}{marker}")
            print("  [H] Help           | [B] Change URL | [Q] Quit")

            action, choice = prompt_choice(
                "Select quantization number",
                max_index=len(quant_groups),
                default_index=default_q_idx,
                allow_back=True,
            )
            if action == "quit":
                print("Exiting.")
                sys.exit(0)
            if action == "back":
                return False
            selected_group_idx = (choice or 1) - 1
            step = 2

        elif step == 2:
            current_group = quant_groups[selected_group_idx]
            entries_in_group = current_group["entries"]
            if len(entries_in_group) == 1:
                selected_entry_idx = 0
                skipped_step2 = True
                step = 3
                continue

            skipped_step2 = False
            print(f"\n--- Step 2 of 5: Select GGUF Model ({current_group['quant']}) ---")
            for idx, entry in enumerate(entries_in_group, start=1):
                if entry["is_split"]:
                    shard_count = len(entry["shards"])
                    detail = f" [merged from {shard_count} split parts]"
                else:
                    detail = ""
                print(f"  [{idx}] {entry['display_name']} ({format_size(entry['size'])}){detail}")
            print("  [H] Help | [B] Back | [Q] Quit")

            action, choice = prompt_choice(
                "Select model number",
                max_index=len(entries_in_group),
                default_index=1,
                allow_back=True,
            )
            if action == "quit":
                print("Exiting.")
                sys.exit(0)
            if action == "back":
                step = 1
                continue
            selected_entry_idx = (choice or 1) - 1
            step = 3

        elif step == 3:
            readme_files = [
                c for c in companion_files if os.path.basename(c["path"]).lower().startswith("readme")
            ]
            all_comp_size = sum(c["size"] or 0 for c in companion_files)
            readme_size = sum(c["size"] or 0 for c in readme_files)

            print("\n--- Step 3 of 5: Select Companion Metadata Files ---")
            print(
                f"  [1] All companion files ({len(companion_files)} files, {format_size(all_comp_size)}) "
                "- README, LICENSE, configs, templates"
            )
            print(
                f"  [2] README only ({len(readme_files)} file{'s' if len(readme_files) != 1 else ''}, "
                f"{format_size(readme_size)})"
            )
            print("  [3] GGUF model file only (no companion files)")
            print("  [H] Help | [B] Back | [Q] Quit")

            action, choice = prompt_choice(
                "Select companion option",
                max_index=3,
                default_index=companion_mode,
                allow_back=True,
            )
            if action == "quit":
                print("Exiting.")
                sys.exit(0)
            if action == "back":
                step = 1 if skipped_step2 else 2
                continue
            companion_mode = choice or 1
            step = 4

        elif step == 4:
            default_path = Path(base_out_dir) / model_name
            print("\n--- Step 4 of 5: Choose Save Folder ---")
            print(f"  Default folder: {default_path}")
            print("  Press Enter to accept default, type a custom path, or enter [H]elp / [B]ack / [Q]uit.")

            try:
                raw_path = input(f"Save folder [{default_path}]: ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nExiting.")
                sys.exit(0)

            low = raw_path.lower()
            if low in ("q", "quit"):
                print("Exiting.")
                sys.exit(0)
            if low in ("h", "?"):
                show_help_screen()
                continue
            if low == "b":
                step = 3
                continue

            dest_dir = default_path if raw_path == "" else Path(os.path.expanduser(raw_path))
            step = 5

        elif step == 5:
            chosen_group = quant_groups[selected_group_idx]
            chosen_entry = chosen_group["entries"][selected_entry_idx]

            if companion_mode == 1:
                chosen_companions = companion_files
            elif companion_mode == 2:
                chosen_companions = [
                    c for c in companion_files if os.path.basename(c["path"]).lower().startswith("readme")
                ]
            else:
                chosen_companions = []

            total_bytes = (chosen_entry["size"] or 0) + sum(c["size"] or 0 for c in chosen_companions)
            resolved_dest = dest_dir.resolve()

            print("\n==============================================================================")
            print("                         DOWNLOAD SUMMARY & CONFIRM")
            print("==============================================================================")
            print(f"  Repository    : {repo_id} (revision: {rev_display})")
            print(f"  Model Name    : {model_name}")
            print(f"  Quantization  : {chosen_group['quant']}")
            if chosen_entry["is_split"]:
                shard_count = len(chosen_entry["shards"])
                split_cmd = None if force_pure_python_merge else find_gguf_split_tool(explicit_llama_dir)
                merger_label = (
                    f"llama-gguf-split ({split_cmd[0]})"
                    if split_cmd
                    else "Built-in pure-Python GGUF merger"
                )
                print(
                    f"  Output GGUF   : {chosen_entry['display_name']} "
                    f"({format_size(chosen_entry['size'])}, merged from {shard_count} split shards)"
                )
                print(f"  Merge Backend : {merger_label}")
                for shard in chosen_entry["shards"]:
                    print(f"                  - {shard['path']} ({format_size(shard['size'])})")
            else:
                print(
                    f"  GGUF File     : {chosen_entry['shards'][0]['path']} "
                    f"({format_size(chosen_entry['size'])})"
                )
            if chosen_companions:
                comp_names = ", ".join(c["path"] for c in chosen_companions)
                print(f"  Companions    : {len(chosen_companions)} file(s) [{comp_names}]")
            else:
                print("  Companions    : None (GGUF only)")
            print(f"  Total Size    : ~{format_size(total_bytes)}")
            print(f"  Save Folder   : {resolved_dest}")
            print("==============================================================================")
            print("  [Y/Enter] Start Download | [B] Back | [H] Help | [Q] Quit")

            try:
                confirm = input("Proceed with download? [Y/n/b/h/q]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print("\nExiting.")
                sys.exit(0)

            if confirm in ("q", "quit"):
                print("Exiting.")
                sys.exit(0)
            if confirm in ("h", "?"):
                show_help_screen()
                continue
            if confirm in ("b", "n", "no"):
                step = 4
                continue
            if confirm in ("", "y", "yes"):
                perform_gguf_downloads(
                    hf_hub=hf_hub,
                    repo_id=repo_id,
                    revision=revision,
                    token=token,
                    dest_dir=dest_dir,
                    gguf_entry=chosen_entry,
                    companion_files=chosen_companions,
                    force_pure_python_merge=force_pure_python_merge,
                    explicit_llama_dir=explicit_llama_dir,
                )
                return True

            print("Invalid input. Press Enter or 'y' to download, 'b' to go back, 'h' for help, or 'q' to quit.")


def run_safetensors_wizard(
    hf_hub: Any,
    repo_id: str,
    model_name: str,
    revision: Optional[str],
    rev_display: str,
    token: Optional[str],
    base_out_dir: str,
    safetensors_shards: List[Dict[str, Any]],
    safetensors_core_files: List[Dict[str, Any]],
    companion_files: List[Dict[str, Any]],
    explicit_llama_dir: Optional[str],
) -> bool:
    total_st_bytes = sum(f["size"] or 0 for f in safetensors_core_files)
    print(
        f"\nDetected {len(safetensors_shards)} .safetensors file(s) "
        f"(total snapshot size: ~{format_size(total_st_bytes)}). No pre-built .gguf files found."
    )

    step = 1
    target_mode: int = 1
    quant_idx: int = 0
    companion_mode: int = 1
    ollama_tag: str = sanitize_ollama_tag(model_name, SAFETENSORS_QUANT_CHOICES[0][0])
    keep_downloaded_st: bool = False
    dest_dir: Path = Path(base_out_dir) / model_name

    while True:
        if step == 1:
            print("\n--- Step 1 of 5: Select Safetensors Target Pipeline ---")
            print("  [1] Convert to standalone .gguf file via llama.cpp (for LM Studio, Strata, llama-server)")
            print("  [2] Import & quantize directly into Ollama (creates Modelfile + runs 'ollama create')")
            print("  [H] Help | [B] Change URL | [Q] Quit")

            action, choice = prompt_choice(
                "Select target workflow",
                max_index=2,
                default_index=target_mode,
                allow_back=True,
            )
            if action == "quit":
                print("Exiting.")
                sys.exit(0)
            if action == "back":
                return False
            target_mode = choice or 1
            step = 2

        elif step == 2:
            print("\n--- Step 2 of 5: Select Target Quantization ---")
            for idx, (q_name, q_desc) in enumerate(SAFETENSORS_QUANT_CHOICES, start=1):
                print(f"  [{idx}] {q_name:<8} - {q_desc}")
            print("  [H] Help | [B] Back | [Q] Quit")

            action, choice = prompt_choice(
                "Select target quantization",
                max_index=len(SAFETENSORS_QUANT_CHOICES),
                default_index=quant_idx + 1,
                allow_back=True,
            )
            if action == "quit":
                print("Exiting.")
                sys.exit(0)
            if action == "back":
                step = 1
                continue
            quant_idx = (choice or 1) - 1
            ollama_tag = sanitize_ollama_tag(model_name, SAFETENSORS_QUANT_CHOICES[quant_idx][0])
            step = 3

        elif step == 3:
            if target_mode == 1:
                readme_files = [
                    c for c in companion_files if os.path.basename(c["path"]).lower().startswith("readme")
                ]
                all_comp_size = sum(c["size"] or 0 for c in companion_files)
                readme_size = sum(c["size"] or 0 for c in readme_files)

                print("\n--- Step 3 of 5: Select Companion Metadata Files ---")
                print(
                    f"  [1] All companion files ({len(companion_files)} files, {format_size(all_comp_size)}) "
                    "- README, LICENSE, configs, templates"
                )
                print(
                    f"  [2] README only ({len(readme_files)} file{'s' if len(readme_files) != 1 else ''}, "
                    f"{format_size(readme_size)})"
                )
                print("  [3] Converted .gguf file only (no companion files)")
                print("  [H] Help | [B] Back | [Q] Quit")

                action, choice = prompt_choice(
                    "Select companion option",
                    max_index=3,
                    default_index=companion_mode,
                    allow_back=True,
                )
                if action == "quit":
                    print("Exiting.")
                    sys.exit(0)
                if action == "back":
                    step = 2
                    continue
                companion_mode = choice or 1
                step = 4
            else:
                print("\n--- Step 3 of 5: Configure Ollama Model Name & Cleanup ---")
                print(f"  Default Ollama model tag: {ollama_tag}")
                print("  Press Enter to accept default tag, type a custom name:tag, or [H]elp / [B]ack / [Q]uit.")

                try:
                    raw_tag = input(f"Ollama model tag [{ollama_tag}]: ").strip()
                except (EOFError, KeyboardInterrupt):
                    print("\nExiting.")
                    sys.exit(0)

                low = raw_tag.lower()
                if low in ("q", "quit"):
                    print("Exiting.")
                    sys.exit(0)
                if low in ("h", "?"):
                    show_help_screen()
                    continue
                if low == "b":
                    step = 2
                    continue

                if raw_tag:
                    ollama_tag = raw_tag

                print("\n  After 'ollama create' copies the model into Ollama's internal store:")
                print("  [1] Delete downloaded .safetensors staging files to save disk space (default)")
                print("  [2] Keep downloaded .safetensors files in the save folder")
                action, cleanup_choice = prompt_choice(
                    "Select post-import cleanup",
                    max_index=2,
                    default_index=2 if keep_downloaded_st else 1,
                    allow_back=True,
                )
                if action == "quit":
                    print("Exiting.")
                    sys.exit(0)
                if action == "back":
                    continue
                keep_downloaded_st = (cleanup_choice == 2)
                step = 4

        elif step == 4:
            default_path = Path(base_out_dir) / model_name
            folder_role = "Output folder" if target_mode == 1 else "Download / staging folder"
            print(f"\n--- Step 4 of 5: Choose {folder_role} ---")
            print(f"  Default folder: {default_path}")
            print("  Press Enter to accept default, type a custom path, or enter [H]elp / [B]ack / [Q]uit.")

            try:
                raw_path = input(f"{folder_role} [{default_path}]: ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nExiting.")
                sys.exit(0)

            low = raw_path.lower()
            if low in ("q", "quit"):
                print("Exiting.")
                sys.exit(0)
            if low in ("h", "?"):
                show_help_screen()
                continue
            if low == "b":
                step = 3
                continue

            dest_dir = default_path if raw_path == "" else Path(os.path.expanduser(raw_path))
            step = 5

        elif step == 5:
            target_quant = SAFETENSORS_QUANT_CHOICES[quant_idx][0]
            resolved_dest = dest_dir.resolve()

            if target_mode == 1:
                if companion_mode == 1:
                    chosen_companions = companion_files
                elif companion_mode == 2:
                    chosen_companions = [
                        c for c in companion_files if os.path.basename(c["path"]).lower().startswith("readme")
                    ]
                else:
                    chosen_companions = []

                output_gguf_name = f"{model_name}-{target_quant}.gguf"
                print("\n==============================================================================")
                print("                   SAFETENSORS -> GGUF SUMMARY & CONFIRM")
                print("==============================================================================")
                print(f"  Repository     : {repo_id} (revision: {rev_display})")
                print(f"  Source Shards  : {len(safetensors_shards)} .safetensors file(s) (~{format_size(total_st_bytes)})")
                print(f"  Pipeline       : llama.cpp (convert_hf_to_gguf.py -> {output_gguf_name})")
                print(f"  Target Quant   : {target_quant}")
                if chosen_companions:
                    comp_names = ", ".join(c["path"] for c in chosen_companions)
                    print(f"  Companions     : {len(chosen_companions)} file(s) [{comp_names}]")
                else:
                    print("  Companions     : None (GGUF only)")
                print(f"  Output Folder  : {resolved_dest}")
                print("==============================================================================")
            else:
                chosen_companions = []
                print("\n==============================================================================")
                print("                  SAFETENSORS -> OLLAMA SUMMARY & CONFIRM")
                print("==============================================================================")
                print(f"  Repository     : {repo_id} (revision: {rev_display})")
                print(f"  Source Shards  : {len(safetensors_shards)} .safetensors file(s) (~{format_size(total_st_bytes)})")
                print(f"  Pipeline       : Ollama Modelfile ('ollama create {ollama_tag}')")
                print(f"  Target Quant   : {target_quant}")
                print(f"  Staging Folder : {resolved_dest} ({'kept after import' if keep_downloaded_st else 'cleaned up after import'})")
                print("==============================================================================")

            print("  [Y/Enter] Start Download & Convert | [B] Back | [H] Help | [Q] Quit")

            try:
                confirm = input("Proceed? [Y/n/b/h/q]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print("\nExiting.")
                sys.exit(0)

            if confirm in ("q", "quit"):
                print("Exiting.")
                sys.exit(0)
            if confirm in ("h", "?"):
                show_help_screen()
                continue
            if confirm in ("b", "n", "no"):
                step = 4
                continue
            if confirm in ("", "y", "yes"):
                if target_mode == 1:
                    perform_safetensors_to_gguf(
                        hf_hub=hf_hub,
                        repo_id=repo_id,
                        model_name=model_name,
                        revision=revision,
                        token=token,
                        dest_dir=dest_dir,
                        core_files=safetensors_core_files,
                        companion_files=chosen_companions,
                        target_quant=target_quant,
                        explicit_llama_dir=explicit_llama_dir,
                    )
                else:
                    perform_safetensors_to_ollama(
                        hf_hub=hf_hub,
                        repo_id=repo_id,
                        revision=revision,
                        token=token,
                        dest_dir=dest_dir,
                        core_files=safetensors_core_files,
                        ollama_tag=ollama_tag,
                        target_quant=target_quant,
                        keep_files=keep_downloaded_st,
                    )
                return True

            print("Invalid input. Press Enter or 'y' to proceed, 'b' to go back, 'h' for help, or 'q' to quit.")


# =============================================================================
# Download, Merge, Conversion & Ollama Execution
# =============================================================================

def merge_split_shards(
    downloaded_shards: List[Path],
    merged_output_path: Path,
    staging_dir: Path,
    force_pure_python_merge: bool = False,
    explicit_llama_dir: Optional[str] = None,
) -> None:
    split_tool_cmd = None if force_pure_python_merge else find_gguf_split_tool(explicit_llama_dir)

    if split_tool_cmd is not None:
        print(f"\nMerging split GGUF shards via {split_tool_cmd[0]} into {merged_output_path.name}...")
        cmd = split_tool_cmd + ["--merge", str(downloaded_shards[0]), str(merged_output_path)]
        try:
            subprocess.check_call(cmd)
        except subprocess.CalledProcessError as exc:
            print(
                f"Warning: External merger exited with code {exc.returncode}. "
                "Falling back to built-in pure-Python GGUF merger..."
            )
            split_tool_cmd = None

    if split_tool_cmd is None:
        print(f"\nMerging split GGUF shards via built-in pure-Python merger into {merged_output_path.name}...")
        try:
            merge_split_gguf_python(downloaded_shards, merged_output_path)
        except Exception as exc:
            print(f"Error: Pure-Python GGUF merge failed: {exc}")
            print(f"Downloaded shards were preserved in: {staging_dir}")
            sys.exit(1)

    if not merged_output_path.is_file() or merged_output_path.stat().st_size == 0:
        print("Error: Merged GGUF file was not created or is empty.")
        print(f"Downloaded shards were preserved in: {staging_dir}")
        sys.exit(1)

    print(f"Merged GGUF ready -> {merged_output_path} ({format_size(merged_output_path.stat().st_size)})")
    print("Cleaning up temporary split shards...")
    shutil.rmtree(staging_dir, ignore_errors=True)


def _download_file_list(
    hf_hub: Any,
    repo_id: str,
    revision: Optional[str],
    token: Optional[str],
    target_dir: Path,
    files: List[Dict[str, Any]],
    start_idx: int = 1,
    total_count: Optional[int] = None,
) -> List[Path]:
    total = total_count if total_count is not None else len(files)
    saved_paths: List[Path] = []
    for offset, item in enumerate(files):
        idx = start_idx + offset
        rel_path = item["path"]
        size_label = format_size(item["size"])
        print(f"[{idx}/{total}] Downloading {rel_path} ({size_label})...")
        try:
            saved = hf_hub.hf_hub_download(
                repo_id=repo_id,
                filename=rel_path,
                local_dir=str(target_dir),
                revision=revision,
                token=token,
            )
            print(f"      Saved -> {saved}")
            saved_paths.append(Path(saved))
        except Exception as exc:
            print(f"Error downloading '{rel_path}': {exc}")
            sys.exit(1)
    return saved_paths


def perform_gguf_downloads(
    hf_hub: Any,
    repo_id: str,
    revision: Optional[str],
    token: Optional[str],
    dest_dir: Path,
    gguf_entry: Dict[str, Any],
    companion_files: List[Dict[str, Any]],
    force_pure_python_merge: bool = False,
    explicit_llama_dir: Optional[str] = None,
) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    shards = gguf_entry["shards"]
    total = len(shards) + len(companion_files)

    print(f"\nDownloading {total} file(s) to {dest_dir.resolve()}...\n")

    if gguf_entry["is_split"]:
        staging_dir = dest_dir / f".split_tmp_{Path(gguf_entry['display_name']).stem}"
        staging_dir.mkdir(parents=True, exist_ok=True)
        downloaded_shards = _download_file_list(
            hf_hub=hf_hub,
            repo_id=repo_id,
            revision=revision,
            token=token,
            target_dir=staging_dir,
            files=shards,
            start_idx=1,
            total_count=total,
        )
        merged_output_path = dest_dir / gguf_entry["display_name"]
        merge_split_shards(
            downloaded_shards=downloaded_shards,
            merged_output_path=merged_output_path,
            staging_dir=staging_dir,
            force_pure_python_merge=force_pure_python_merge,
            explicit_llama_dir=explicit_llama_dir,
        )
    else:
        _download_file_list(
            hf_hub=hf_hub,
            repo_id=repo_id,
            revision=revision,
            token=token,
            target_dir=dest_dir,
            files=shards,
            start_idx=1,
            total_count=total,
        )

    if companion_files:
        _download_file_list(
            hf_hub=hf_hub,
            repo_id=repo_id,
            revision=revision,
            token=token,
            target_dir=dest_dir,
            files=companion_files,
            start_idx=len(shards) + 1,
            total_count=total,
        )

    print("\nAll downloads completed successfully.")


def perform_safetensors_to_gguf(
    hf_hub: Any,
    repo_id: str,
    model_name: str,
    revision: Optional[str],
    token: Optional[str],
    dest_dir: Path,
    core_files: List[Dict[str, Any]],
    companion_files: List[Dict[str, Any]],
    target_quant: str,
    explicit_llama_dir: Optional[str] = None,
) -> None:
    need_quantize = target_quant not in ("BF16", "F16")
    convert_script, quantize_bin = ensure_llama_cpp_tools(
        need_quantize=need_quantize,
        explicit_llama_dir=explicit_llama_dir,
    )

    dest_dir.mkdir(parents=True, exist_ok=True)
    staging_dir = dest_dir / f".safetensors_tmp_{model_name}"
    staging_dir.mkdir(parents=True, exist_ok=True)

    core_names = {f["path"] for f in core_files}
    extra_companions = [c for c in companion_files if c["path"] not in core_names]
    total_downloads = len(core_files) + len(extra_companions)

    print(f"\nDownloading {len(core_files)} model file(s) for GGUF conversion...\n")
    _download_file_list(
        hf_hub=hf_hub,
        repo_id=repo_id,
        revision=revision,
        token=token,
        target_dir=staging_dir,
        files=core_files,
        start_idx=1,
        total_count=total_downloads,
    )

    for comp in companion_files:
        staged_comp = staging_dir / comp["path"]
        if staged_comp.is_file():
            shutil.copy2(staged_comp, dest_dir / comp["path"])

    if extra_companions:
        _download_file_list(
            hf_hub=hf_hub,
            repo_id=repo_id,
            revision=revision,
            token=token,
            target_dir=dest_dir,
            files=extra_companions,
            start_idx=len(core_files) + 1,
            total_count=total_downloads,
        )

    base_outtype = target_quant.lower() if target_quant in ("BF16", "F16") else "bf16"
    intermediate_gguf = staging_dir / f"{model_name}-{base_outtype.upper()}.gguf"
    final_gguf = dest_dir / f"{model_name}-{target_quant}.gguf"

    print(f"\nConverting .safetensors to {base_outtype.upper()} GGUF via {convert_script.name}...")
    convert_cmd = [
        sys.executable,
        str(convert_script),
        str(staging_dir),
        "--outfile",
        str(intermediate_gguf),
        "--outtype",
        base_outtype,
    ]
    try:
        subprocess.check_call(convert_cmd)
    except subprocess.CalledProcessError as exc:
        print(f"Error: convert_hf_to_gguf.py failed with exit code {exc.returncode}.")
        print(f"Downloaded files were preserved in: {staging_dir}")
        sys.exit(1)

    if not need_quantize or quantize_bin is None:
        actual_name = intermediate_gguf.name if quantize_bin is None and need_quantize else final_gguf.name
        target_path = dest_dir / actual_name
        shutil.move(str(intermediate_gguf), str(target_path))
        print(f"\nSaved GGUF -> {target_path} ({format_size(target_path.stat().st_size)})")
    else:
        print(f"\nQuantizing to {target_quant} via {quantize_bin.name}...")
        quant_cmd = [str(quantize_bin), str(intermediate_gguf), str(final_gguf), target_quant]
        try:
            subprocess.check_call(quant_cmd)
        except subprocess.CalledProcessError as exc:
            print(f"Error: llama-quantize failed with exit code {exc.returncode}.")
            print(f"Intermediate 16-bit GGUF and staging files preserved in: {staging_dir}")
            sys.exit(1)

        if not final_gguf.is_file() or final_gguf.stat().st_size == 0:
            print("Error: Quantized GGUF file was not created or is empty.")
            sys.exit(1)

        print(f"\nQuantized GGUF ready -> {final_gguf} ({format_size(final_gguf.stat().st_size)})")

    print("Cleaning up temporary .safetensors staging files...")
    shutil.rmtree(staging_dir, ignore_errors=True)
    print("\nConversion completed successfully.")


def perform_safetensors_to_ollama(
    hf_hub: Any,
    repo_id: str,
    revision: Optional[str],
    token: Optional[str],
    dest_dir: Path,
    core_files: List[Dict[str, Any]],
    ollama_tag: str,
    target_quant: str,
    keep_files: bool,
) -> None:
    ollama_bin = ensure_ollama_binary()
    dest_dir.mkdir(parents=True, exist_ok=True)

    print(f"\nDownloading {len(core_files)} model file(s) to {dest_dir.resolve()}...\n")
    _download_file_list(
        hf_hub=hf_hub,
        repo_id=repo_id,
        revision=revision,
        token=token,
        target_dir=dest_dir,
        files=core_files,
        start_idx=1,
        total_count=len(core_files),
    )

    modelfile_path = dest_dir / "Modelfile"
    modelfile_path.write_text("FROM .\n", encoding="utf-8")

    cmd = [str(ollama_bin), "create", ollama_tag, "-f", str(modelfile_path)]
    if target_quant not in ("BF16", "F16"):
        cmd.extend(["--quantize", target_quant])

    print(f"\nImporting model into Ollama as '{ollama_tag}'...")
    print(f"Running: {' '.join(cmd)}\n")
    try:
        subprocess.check_call(cmd, cwd=str(dest_dir))
    except subprocess.CalledProcessError as exc:
        print(f"\nError: 'ollama create' failed with exit code {exc.returncode}.")
        print(f"Downloaded files were preserved in: {dest_dir.resolve()}")
        sys.exit(1)

    if not keep_files:
        print("\nCleaning up downloaded .safetensors staging folder...")
        shutil.rmtree(dest_dir, ignore_errors=True)

    print(f"\nSuccessfully imported '{ollama_tag}' into Ollama. Run it with: ollama run {ollama_tag}")


# =============================================================================
# Main Entrypoint
# =============================================================================

def run_wizard(
    hf_hub: Any,
    initial_url: Optional[str],
    base_out_dir: str,
    token: Optional[str],
    force_pure_python_merge: bool = False,
    explicit_llama_dir: Optional[str] = None,
) -> None:
    while True:
        owner, model_name, repo_id, revision = prompt_url_interactive(initial_url)
        initial_url = None

        rev_display = revision if revision else "main (default)"
        auth_display = "Yes (HF_TOKEN detected)" if token else "No (public access)"
        print(f"\nInspecting repository: {repo_id} | Revision: {rev_display} | Auth: {auth_display}")

        try:
            gguf_entries, safetensors_shards, safetensors_core_files, companion_files = fetch_repo_files(
                hf_hub, repo_id, revision, token
            )
        except RuntimeError as exc:
            print(f"Error: {exc}")
            sys.exit(1)

        if gguf_entries:
            completed = run_gguf_wizard(
                hf_hub=hf_hub,
                repo_id=repo_id,
                model_name=model_name,
                revision=revision,
                rev_display=rev_display,
                token=token,
                base_out_dir=base_out_dir,
                gguf_entries=gguf_entries,
                companion_files=companion_files,
                force_pure_python_merge=force_pure_python_merge,
                explicit_llama_dir=explicit_llama_dir,
            )
            if completed:
                return
        elif safetensors_shards:
            completed = run_safetensors_wizard(
                hf_hub=hf_hub,
                repo_id=repo_id,
                model_name=model_name,
                revision=revision,
                rev_display=rev_display,
                token=token,
                base_out_dir=base_out_dir,
                safetensors_shards=safetensors_shards,
                safetensors_core_files=safetensors_core_files,
                companion_files=companion_files,
                explicit_llama_dir=explicit_llama_dir,
            )
            if completed:
                return
        else:
            print(
                f"Error: Neither .gguf nor .safetensors model files were found in '{repo_id}' "
                f"(revision: {rev_display})."
            )
            sys.exit(1)


def main() -> None:
    args = parse_args()
    hf_hub = ensure_huggingface_hub()
    token = os.environ.get("HF_TOKEN") or None
    run_wizard(
        hf_hub=hf_hub,
        initial_url=args.url,
        base_out_dir=args.out,
        token=token,
        force_pure_python_merge=args.pure_python_merge,
        explicit_llama_dir=args.llama_cpp,
    )


if __name__ == "__main__":
    main()
