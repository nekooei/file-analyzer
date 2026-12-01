"""Generate a synthetic tree with known duplicate and variant groups.

The manifest is the ground truth from how the files were written (shared bytes,
hardlinks, truncated prefixes, zero-filled copies). It does not call the scanner,
so an integration test can compare the pipeline against it.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict


class VariantManifest(TypedDict):
    paths: list[str]
    truncated: list[str]
    zero_filled: list[str]


class Manifest(TypedDict):
    root: str
    file_count: int
    exact: list[list[str]]
    variants: list[VariantManifest]
    hardlink_only: list[list[str]]
    zero_byte: list[str]


_PERSIAN = ("عکس", "سند", "گزارش", "پوشه")
_EXTENSIONS = (".txt", ".jpg", ".bin", ".pdf", ".dat")
_STYLES = ("trunc", "zero", "flip", "copyof", "copy2", "tilde")


@dataclass
class _Item:
    rel: str
    content_id: int
    inode_id: int
    family: int
    in_name_group: bool
    truncated: bool
    zero_filled: bool
    size: int


@dataclass
class _Original:
    item: _Item
    filename: str
    directory: Path
    path: Path


def _render(content_id: int) -> bytes:
    length = 96 + (content_id % 64)
    header = content_id.to_bytes(8, "little")
    pattern = header + bytes((content_id + index) % 256 for index in range(24))
    return (pattern * ((length // len(pattern)) + 1))[:length]


def _base_name(index: int) -> str:
    ext = _EXTENSIONS[index % len(_EXTENSIONS)]
    if index % 17 == 0:
        return f"{_PERSIAN[index % len(_PERSIAN)]}_{index}{ext}"
    return f"file_{index}{ext}"


def _variant_name(filename: str, style: str) -> str:
    stem, ext = os.path.splitext(filename)
    if style == "trunc":
        return f"{stem} (1){ext}"
    if style == "zero":
        return f"{stem} - Copy{ext}"
    if style == "flip":
        return f"{stem}_copy{ext}"
    if style == "copyof":
        return f"Copy of {stem}{ext}"
    if style == "copy2":
        return f"{stem} - Copy (2){ext}"
    return f"{stem}~1{ext}"


def _variant_bytes(style: str, original: bytes) -> tuple[bytes, bool, bool]:
    if style in ("trunc", "tilde"):
        return original[: max(1, len(original) // 2)], True, False
    if style in ("zero", "copy2"):
        return bytes(len(original)), False, True
    flipped = bytearray(original)
    flipped[-1] ^= 0xFF
    return bytes(flipped), False, False


def generate(
    root: Path,
    *,
    files: int,
    dup_ratio: float,
    variant_ratio: float,
    seed: int,
) -> Manifest:
    if files < 1:
        raise ValueError("files must be >= 1")
    if not 0.0 <= dup_ratio <= 1.0:
        raise ValueError("dup_ratio must be between 0 and 1")
    if not 0.0 <= variant_ratio <= 1.0:
        raise ValueError("variant_ratio must be between 0 and 1")
    root = root.resolve()
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    rng = random.Random(seed)
    directories = [root]
    for index in range(max(4, files // 40)):
        parent = directories[rng.randrange(len(directories))]
        name = f"{_PERSIAN[index % len(_PERSIAN)]}_{index}" if index % 7 == 0 else f"d{index}"
        path = parent / name
        path.mkdir()
        directories.append(path)

    bodies: dict[int, bytes] = {}
    byte_ids: dict[bytes, int] = {}
    items: list[_Item] = []
    originals: list[_Original] = []
    next_content = 1
    next_inode = 1

    def intern(data: bytes) -> int:
        nonlocal next_content
        existing = byte_ids.get(data)
        if existing is not None:
            return existing
        content_id = next_content
        next_content += 1
        byte_ids[data] = content_id
        bodies[content_id] = data
        return content_id

    def add(
        directory: Path,
        filename: str,
        data: bytes,
        *,
        content_id: int,
        inode_id: int,
        family: int,
        in_name_group: bool,
        truncated: bool,
        zero_filled: bool,
    ) -> _Item:
        path = directory / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        item = _Item(
            rel=path.relative_to(root).as_posix(),
            content_id=content_id,
            inode_id=inode_id,
            family=family,
            in_name_group=in_name_group,
            truncated=truncated,
            zero_filled=zero_filled,
            size=len(data),
        )
        items.append(item)
        return item

    for index in range(files):
        if originals and rng.random() < dup_ratio:
            source = rng.choice(originals)
            filename = f"dup{index}_{source.filename}"
            folder = directories[rng.randrange(len(directories))]
            inode_id = next_inode
            next_inode += 1
            add(
                folder,
                filename,
                bodies[source.item.content_id],
                content_id=source.item.content_id,
                inode_id=inode_id,
                family=source.item.family,
                in_name_group=False,
                truncated=False,
                zero_filled=False,
            )
            continue
        data = _render(next_content)
        content_id = intern(data)
        filename = _base_name(index)
        folder = directories[rng.randrange(len(directories))]
        inode_id = next_inode
        next_inode += 1
        item = add(
            folder,
            filename,
            data,
            content_id=content_id,
            inode_id=inode_id,
            family=index,
            in_name_group=True,
            truncated=False,
            zero_filled=False,
        )
        originals.append(_Original(item, filename, folder, folder / filename))

    same_dir = root / "same_name"
    for source in originals[: min(5, len(originals))]:
        inode_id = next_inode
        next_inode += 1
        add(
            same_dir,
            source.filename,
            bodies[source.item.content_id],
            content_id=source.item.content_id,
            inode_id=inode_id,
            family=source.item.family,
            in_name_group=True,
            truncated=False,
            zero_filled=False,
        )

    link_dir = root / "links"
    link_dir.mkdir(exist_ok=True)
    # A private file that is never byte-copied, so the hardlink pair is not a duplicate group.
    link_body = _render(next_content + 1_000_000)
    link_content = intern(link_body)
    link_inode = next_inode
    next_inode += 1
    link_source = add(
        link_dir,
        "hardlink_source.bin",
        link_body,
        content_id=link_content,
        inode_id=link_inode,
        family=10_000_000,
        in_name_group=True,
        truncated=False,
        zero_filled=False,
    )
    link_dest = link_dir / "hardlink_source_link.bin"
    os.link(link_dir / "hardlink_source.bin", link_dest)
    items.append(
        _Item(
            rel=link_dest.relative_to(root).as_posix(),
            content_id=link_content,
            inode_id=link_inode,
            family=link_source.family,
            in_name_group=True,
            truncated=False,
            zero_filled=False,
            size=link_source.size,
        )
    )

    if originals and variant_ratio > 0:
        count = max(1, int(len(originals) * variant_ratio))
        for offset, source in enumerate(rng.sample(originals, min(count, len(originals)))):
            style = _STYLES[offset % len(_STYLES)]
            data, truncated, zero_filled = _variant_bytes(style, bodies[source.item.content_id])
            content_id = intern(data)
            inode_id = next_inode
            next_inode += 1
            add(
                source.directory,
                _variant_name(source.filename, style),
                data,
                content_id=content_id,
                inode_id=inode_id,
                family=source.item.family,
                in_name_group=True,
                truncated=truncated,
                zero_filled=zero_filled,
            )

    zero_dir = root / "zeros"
    for name in ("empty.txt", "empty (1).txt", "خالی.txt"):
        inode_id = next_inode
        next_inode += 1
        add(
            zero_dir,
            name,
            b"",
            content_id=-1,
            inode_id=inode_id,
            family=-1,
            in_name_group=False,
            truncated=False,
            zero_filled=False,
        )

    return _manifest(root, items)


def _manifest(root: Path, items: list[_Item]) -> Manifest:
    by_content: dict[int, list[_Item]] = defaultdict(list)
    for item in items:
        if item.size > 0 and item.content_id >= 0:
            by_content[item.content_id].append(item)
    exact = [
        sorted(item.rel for item in group)
        for group in by_content.values()
        if len({item.inode_id for item in group}) >= 2
    ]
    by_family: dict[int, list[_Item]] = defaultdict(list)
    for item in items:
        if item.in_name_group and item.size > 0 and item.family >= 0:
            by_family[item.family].append(item)
    variants: list[VariantManifest] = []
    for group in by_family.values():
        contents = {item.content_id for item in group}
        if len(group) < 2 or len(contents) < 2:
            continue
        variants.append(
            {
                "paths": sorted(item.rel for item in group),
                "truncated": sorted(item.rel for item in group if item.truncated),
                "zero_filled": sorted(item.rel for item in group if item.zero_filled),
            }
        )
    by_inode: dict[int, list[_Item]] = defaultdict(list)
    for item in items:
        if item.size > 0:
            by_inode[item.inode_id].append(item)
    hardlink_only: list[list[str]] = []
    for group in by_inode.values():
        if len(group) < 2:
            continue
        content_id = group[0].content_id
        inodes = {
            item.inode_id for item in items if item.content_id == content_id and item.size > 0
        }
        if len(inodes) < 2:
            hardlink_only.append(sorted(item.rel for item in group))
    exact.sort()
    variants.sort(key=lambda item: item["paths"])
    hardlink_only.sort()
    return {
        "root": str(root),
        "file_count": len(items),
        "exact": exact,
        "variants": variants,
        "hardlink_only": hardlink_only,
        "zero_byte": sorted(item.rel for item in items if item.size == 0),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate a synthetic duplicate corpus")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--files", type=int, default=1000)
    parser.add_argument("--dup-ratio", type=float, default=0.2)
    parser.add_argument("--variant-ratio", type=float, default=0.1)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--manifest", type=Path, default=None)
    args = parser.parse_args(argv)
    manifest = generate(
        args.root,
        files=args.files,
        dup_ratio=args.dup_ratio,
        variant_ratio=args.variant_ratio,
        seed=args.seed,
    )
    destination = args.manifest
    if destination is None:
        destination = args.root.resolve().parent / f"{args.root.resolve().name}.manifest.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"files={manifest['file_count']}")
    print(f"exact_groups={len(manifest['exact'])}")
    print(f"variant_groups={len(manifest['variants'])}")
    print(f"manifest={destination}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
