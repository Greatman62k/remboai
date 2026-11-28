#!/usr/bin/env python3
"""Render the curated repository tree embedded in the root README.

    python scripts/render_repo_tree.py                 # print the tree
    python scripts/render_repo_tree.py --write          # update only the marked README block
    python scripts/render_repo_tree.py --check          # verify the README block is current

The curated map intentionally excludes local, generated, and secret-bearing files.
"""
from __future__ import annotations

import argparse
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
START = "<!-- repository-tree:start -->"
END = "<!-- repository-tree:end -->"

# Keep this map focused on the parts of the repository a contributor needs first.
TREE_PATHS = (
    "app/agent/",
    "app/ai/",
    "app/channels/",
    "app/glance_api.py",
    "app/main.py",
    "config/remboai_agent_policy.json",
    "deploy/Caddyfile",
    "deploy/docker-compose.prod.yml",
    "deploy/docker-compose.staging.yml",
    "docs/DEPLOY.md",
    "docs/glance.md",
    "migrations/",
    "scripts/doctor.py",
    "scripts/render_repo_tree.py",
    "scripts/seed_glance_staging.py",
    "site/",
    "tests/",
    ".env.example",
    "CHANGELOG.md",
    "Dockerfile",
    "docker-compose.test.yml",
    "docker-compose.yml",
    "LICENSE",
    "requirements.txt",
)


class TreeNode(dict[str, "TreeNode"]):
    is_directory: bool

    def __init__(self, *, is_directory: bool = False) -> None:
        super().__init__()
        self.is_directory = is_directory


def build_tree(root: Path = ROOT) -> TreeNode:
    tree = TreeNode(is_directory=True)
    for relative in TREE_PATHS:
        is_directory = relative.endswith("/")
        parts = relative.rstrip("/").split("/")
        path = root.joinpath(*parts)
        if not path.exists() or (is_directory and not path.is_dir()) or (not is_directory and not path.is_file()):
            raise FileNotFoundError(f"README tree entry is missing or has changed type: {relative}")

        node = tree
        for index, part in enumerate(parts):
            final = index == len(parts) - 1
            child = node.setdefault(part, TreeNode(is_directory=not final or is_directory))
            if final:
                child.is_directory = is_directory
            node = child
    return tree


def render(root: Path = ROOT) -> str:
    tree = build_tree(root)
    lines = [root.name + "/"]

    def append_children(node: TreeNode, prefix: str) -> None:
        entries = list(node.items())
        for index, (name, child) in enumerate(entries):
            last = index == len(entries) - 1
            connector = "└── " if last else "├── "
            label = name + ("/" if child.is_directory else "")
            lines.append(prefix + connector + label)
            if child:
                append_children(child, prefix + ("    " if last else "│   "))

    append_children(tree, "")
    return "\n".join(lines)


def marked_block(root: Path = ROOT) -> str:
    return f"{START}\n```text\n{render(root)}\n```\n{END}"


def replace_block(document: str, replacement: str) -> str:
    if document.count(START) != 1 or document.count(END) != 1:
        raise ValueError("README must contain exactly one repository-tree marker pair")
    start = document.index(START)
    end = document.index(END, start) + len(END)
    return document[:start] + replacement + document[end:]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="update only the marked block in README.md")
    mode.add_argument("--check", action="store_true", help="fail if the marked README block differs")
    parser.add_argument("--readme", type=Path, default=README, help="README path (default: repository README.md)")
    args = parser.parse_args()

    block = marked_block()
    if not args.write and not args.check:
        print(render())
        return 0

    document = args.readme.read_text(encoding="utf-8")
    updated = replace_block(document, block)
    if args.check:
        if updated != document:
            print("README repository tree is out of date; run: python scripts/render_repo_tree.py --write")
            return 1
        print("README repository tree is current.")
        return 0

    args.readme.write_text(updated, encoding="utf-8")
    print(f"Updated the marked repository tree in {args.readme}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
