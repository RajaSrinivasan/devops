#!/usr/bin/env python3
"""Unified build, documentation, nanopb, and release driver for stm32disco.

Replaces the historic shell helpers (Prj/buildall.sh, Prj/codemdall.sh,
Prj/docall.sh, Prj/makedoc.sh, Prj/98_Utils/buildall.sh, messages/build.sh,
and the per-project build_images.sh steps) with one standard-library CLI.
Alire still builds Ada/GPR projects; this script only orchestrates order,
environment, and artifact collection.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence


REPO_ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = REPO_ROOT / "workflow.toml"


class WorkflowError(Exception):
    """A recoverable workflow failure with a user-facing message."""


@dataclass
class Project:
    name: str
    path: Path
    kind: str
    toolchain: str
    depends: list[str] = field(default_factory=list)
    requires: list[str] = field(default_factory=list)
    nanopb_protos: list[str] = field(default_factory=list)
    nanopb_out: str = "c_src"
    codemd_globs: list[str] = field(default_factory=list)
    codemd_extra: list[list[str]] = field(default_factory=list)
    images: bool = False
    copy_bin_to: str | None = None
    nanopb_sources: list[str] = field(default_factory=list)

    @property
    def directory(self) -> Path:
        return self.path


@dataclass
class Catalog:
    root: Path
    raw: dict
    projects: dict[str, Project]
    defaults: dict[str, list[str]]
    toolchains: dict[str, str]
    workspace: dict[str, str]

    def get(self, name: str) -> Project:
        if name not in self.projects:
            raise WorkflowError(f"unknown project directory: {name}")
        return self.projects[name]


@dataclass
class Options:
    dry_run: bool = False
    verbose: bool = False
    keep_going: bool = False
    skip_deps: bool = False
    skip_nanopb: bool = False
    config_path: Path = DEFAULT_CONFIG


class Runner:
    def __init__(self, catalog: Catalog, options: Options):
        self.catalog = catalog
        self.options = options
        self.failures: list[str] = []
        self.env = workspace_env(catalog)
        self._selected_toolchain: str | None = None
        self._nanopb_python: str | None = None

    def log(self, message: str) -> None:
        print(message, flush=True)

    def debug(self, message: str) -> None:
        if self.options.verbose:
            print(message, flush=True)

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str] | None:
        rendered = " ".join(argv)
        location = f" (in {cwd})" if cwd else ""
        self.log(f"+ {rendered}{location}")
        if self.options.dry_run:
            return None
        try:
            completed = subprocess.run(
                list(argv),
                cwd=str(cwd) if cwd else None,
                env=env or self.env,
                check=False,
                text=True,
            )
        except FileNotFoundError as exc:
            raise WorkflowError(f"command not found: {argv[0]}") from exc
        if check and completed.returncode != 0:
            raise WorkflowError(
                f"command failed ({completed.returncode}): {rendered}{location}"
            )
        return completed

    def record_failure(self, name: str, error: Exception) -> None:
        message = f"{name}: {error}"
        self.failures.append(message)
        self.log(f"FAILED {message}")
        if not self.options.keep_going:
            raise WorkflowError(message) from error


def load_catalog(config_path: Path, root: Path | None = None) -> Catalog:
    root = root or REPO_ROOT
    if not config_path.is_file():
        raise WorkflowError(f"config file not found: {config_path}")
    with config_path.open("rb") as handle:
        raw = tomllib.load(handle)

    projects: dict[str, Project] = {}
    for entry in raw.get("project", []):
        project = Project(
            name=entry["name"],
            path=(root / entry["path"]).resolve(),
            kind=entry.get("kind", "app"),
            toolchain=entry.get("toolchain", "arm"),
            depends=list(entry.get("depends", [])),
            requires=list(entry.get("requires", [])),
            nanopb_protos=list(entry.get("nanopb_protos", [])),
            nanopb_out=entry.get("nanopb_out", "c_src"),
            codemd_globs=list(entry.get("codemd_globs", [])),
            codemd_extra=[list(group) for group in entry.get("codemd_extra", [])],
            images=bool(entry.get("images", False)),
            copy_bin_to=entry.get("copy_bin_to"),
            nanopb_sources=list(entry.get("nanopb_sources", [])),
        )
        projects[project.name] = project

    return Catalog(
        root=root,
        raw=raw,
        projects=projects,
        defaults={key: list(value) for key, value in raw.get("defaults", {}).items()},
        toolchains=dict(raw.get("toolchains", {})),
        workspace=dict(raw.get("workspace", {})),
    )


def workspace_env(catalog: Catalog) -> dict[str, str]:
    env = os.environ.copy()
    root = catalog.root
    workspace = catalog.workspace
    env["TOP"] = str(root)
    env["PRJ"] = str(root / workspace.get("prj", "Prj"))
    env["COMMON"] = str(root / workspace.get("common", "Prj/00_common"))
    env["TOOLKIT"] = str(root / workspace.get("toolkit", "Prj/00_toolkit"))
    env["ADL"] = str(root / workspace.get("adl", "adl"))
    env["NANOPBDIR"] = str(root / workspace.get("nanopb", "nanopb"))
    env["UTILTOP"] = str(root / workspace.get("utils", "Prj/98_Utils"))
    env["DOCTOP"] = str(root / workspace.get("doc", "Prj/99_doc"))
    home_bin = str(Path.home() / "bin")
    path = env.get("PATH", "")
    if home_bin not in path.split(os.pathsep):
        env["PATH"] = home_bin + os.pathsep + path
    env.setdefault("LANG", "en_US.UTF-8")
    env.setdefault("LC_ALL", "en_US.UTF-8")
    return env


def normalize_name(token: str) -> str:
    text = token.strip().strip("/")
    if text.startswith("Prj/"):
        text = text[4:]
    return text


def resolve_names(catalog: Catalog, tokens: Sequence[str]) -> list[str]:
    if not tokens:
        return []
    resolved: list[str] = []
    for token in tokens:
        name = normalize_name(token)
        if name in catalog.projects:
            resolved.append(name)
            continue
        matches = [
            project.name
            for project in catalog.projects.values()
            if project.name.endswith("/" + name) or project.path.name == name
        ]
        unique = list(dict.fromkeys(matches))
        if len(unique) == 1:
            resolved.append(unique[0])
            continue
        if name in {"98_Utils", "utils"}:
            resolved.extend(catalog.defaults.get("utils", []))
            continue
        if name in {"updtime", "updtime.proto", "proto"}:
            resolved.extend(catalog.defaults.get("proto", ["00_common"]))
            continue
        if name in {"attic", "attic/11x"}:
            resolved.extend(catalog.defaults.get("attic", []))
            continue
        if not unique:
            raise WorkflowError(f"unknown project directory: {token}")
        raise WorkflowError(
            f"ambiguous project directory {token!r}: {', '.join(unique)}"
        )
    return list(dict.fromkeys(resolved))


def default_names(catalog: Catalog, command: str) -> list[str]:
    mapping = {
        "build": "build",
        "codemd": "codemd",
        "docs": "docs",
        "release": "release",
        "utils": "utils",
        "nanopb": "nanopb",
        "proto": "proto",
        "images": "release",
        "attic": "attic",
    }
    key = mapping.get(command, command)
    names = catalog.defaults.get(key)
    if not names:
        raise WorkflowError(f"no default directory list for command {command}")
    return list(names)


def expand_with_deps(catalog: Catalog, names: Sequence[str], skip_deps: bool) -> list[str]:
    if skip_deps:
        return list(names)
    ordered: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visited:
            return
        if name in visiting:
            raise WorkflowError(f"dependency cycle involving {name}")
        visiting.add(name)
        project = catalog.get(name)
        for dep in project.depends:
            visit(dep)
        visiting.remove(name)
        visited.add(name)
        ordered.append(name)

    for name in names:
        visit(name)
    return ordered


def expand_globs(base: Path, patterns: Iterable[str]) -> list[Path]:
    matches: list[Path] = []
    seen: set[Path] = set()
    for pattern in patterns:
        for path in sorted(base.glob(pattern)):
            resolved = path.resolve()
            if resolved in seen or not path.is_file():
                continue
            seen.add(resolved)
            matches.append(path)
    return matches


def select_toolchain(runner: Runner, toolchain_key: str) -> None:
    crate = runner.catalog.toolchains.get(toolchain_key, toolchain_key)
    if runner._selected_toolchain == crate:
        return
    candidates = [crate]
    if toolchain_key == "native":
        candidates.extend(["gnat_native", "gnat_external"])
    last_error: Exception | None = None
    for candidate in dict.fromkeys(candidates):
        try:
            runner.run(["alr", "-n", "toolchain", "--select", candidate])
            runner._selected_toolchain = crate
            return
        except WorkflowError as exc:
            last_error = exc
            runner.debug(f"toolchain {candidate} not selected: {exc}")
    if runner.options.dry_run:
        runner._selected_toolchain = crate
        return
    raise WorkflowError(
        f"unable to select {toolchain_key} toolchain ({crate})"
    ) from last_error


def check_requires(catalog: Catalog, project: Project) -> None:
    missing = [item for item in project.requires if not (catalog.root / item).exists()]
    if missing:
        raise WorkflowError(
            f"{project.name} requires missing path(s): {', '.join(missing)}"
        )


def python_has_grpc_tools(python: str) -> bool:
    result = subprocess.run(
        [python, "-c", "import grpc_tools.protoc"],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def nanopb_python(runner: Runner) -> str:
    if runner._nanopb_python:
        return runner._nanopb_python
    if runner.options.dry_run:
        runner._nanopb_python = sys.executable
        return runner._nanopb_python
    if python_has_grpc_tools(sys.executable):
        runner._nanopb_python = sys.executable
        return runner._nanopb_python

    venv_dir = runner.catalog.root / runner.catalog.workspace.get(
        "venv_dir", ".workflow-venv"
    )
    python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    venv_bin = str(python.parent)
    try:
        if not python.is_file():
            runner.run([sys.executable, "-m", "venv", str(venv_dir)])
        if not python_has_grpc_tools(str(python)):
            runner.run(
                [str(python), "-m", "pip", "install", "--upgrade", "pip", "protobuf", "grpcio-tools"]
            )
        runner.env["PATH"] = venv_bin + os.pathsep + runner.env.get("PATH", "")
        runner._nanopb_python = str(python)
        return runner._nanopb_python
    except WorkflowError as exc:
        runner.log(f"venv setup failed ({exc}); falling back to pip --user")
        try:
            runner.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--user",
                    "protobuf",
                    "grpcio-tools",
                ]
            )
        except WorkflowError as pip_exc:
            raise WorkflowError(
                "grpcio-tools is required for nanopb generation; "
                "install python3-venv or pip install grpcio-tools"
            ) from pip_exc
        if not python_has_grpc_tools(sys.executable):
            raise WorkflowError(
                "grpcio-tools is required for nanopb generation; "
                "install python3-venv or pip install grpcio-tools"
            )
        runner._nanopb_python = sys.executable
        return runner._nanopb_python


def nanopb_outputs_present(project: Project) -> bool:
    out_dir = project.directory / project.nanopb_out
    return any(out_dir.glob("*.pb.c")) and any(out_dir.glob("*.pb.h"))


def generate_nanopb(runner: Runner, project: Project) -> None:
    if not project.nanopb_protos:
        runner.debug(f"{project.name}: no nanopb inputs")
        return
    nanopb_dir = Path(runner.env["NANOPBDIR"])
    generator = nanopb_dir / "generator" / "protoc"
    if not runner.options.dry_run and not generator.is_file():
        raise WorkflowError(
            f"nanopb generator not found at {generator}; run git submodule update --init nanopb"
        )
    out_dir = project.directory / project.nanopb_out
    if not runner.options.dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)
    try:
        python = nanopb_python(runner)
    except WorkflowError:
        if nanopb_outputs_present(project):
            runner.log(
                f"{project.name}: nanopb generator unavailable; "
                f"using committed files in {project.nanopb_out}/"
            )
            return
        raise
    proto_files = expand_globs(project.directory, project.nanopb_protos)
    if not proto_files and not runner.options.dry_run:
        raise WorkflowError(f"{project.name}: no .proto files matched {project.nanopb_protos}")
    if not proto_files:
        proto_files = [project.directory / pattern for pattern in project.nanopb_protos]
    env = dict(runner.env)
    env["PATH"] = str(Path(python).parent) + os.pathsep + env.get("PATH", "")
    for proto in proto_files:
        runner.run(
            [
                python,
                str(generator),
                f"--nanopb_out={out_dir}",
                proto.name,
            ],
            cwd=proto.parent,
            env=env,
        )


def build_project(runner: Runner, project: Project) -> None:
    check_requires(runner.catalog, project)
    if project.kind == "proto":
        # Source-only trees have no alire.toml / .gpr. Precompile .proto files
        # here; libraries that list those directories in Source_Dirs compile
        # the generated C with alr.
        if not runner.options.skip_nanopb:
            generate_nanopb(runner, project)
        return
    select_toolchain(runner, project.toolchain)
    if not runner.options.skip_nanopb:
        for source_name in project.nanopb_sources:
            generate_nanopb(runner, runner.catalog.get(source_name))
        if project.nanopb_protos:
            generate_nanopb(runner, project)
    if not runner.options.dry_run and not (project.directory / "alire.toml").is_file():
        raise WorkflowError(f"{project.name}: missing alire.toml in {project.directory}")
    runner.run(["alr", "-n", "build"], cwd=project.directory)
    if project.copy_bin_to:
        copy_binaries(runner, project)


def copy_binaries(runner: Runner, project: Project) -> None:
    destination = runner.catalog.root / project.copy_bin_to
    source = project.directory / "bin"
    runner.log(f"+ copy {source}/* -> {destination}")
    if runner.options.dry_run:
        return
    destination.mkdir(parents=True, exist_ok=True)
    if not source.is_dir():
        raise WorkflowError(f"{project.name}: no bin/ directory to copy")
    for item in source.iterdir():
        target = destination / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target)


def relative_arg(path: Path, base: Path) -> str:
    return os.path.relpath(path, base)


def run_codemd(runner: Runner, project: Project) -> None:
    globs = project.codemd_globs or ["src/*.ad*", "imports/*.ad*", "*.gpr"]
    files = expand_globs(project.directory, globs)
    extra_groups = [expand_globs(project.directory, group) for group in project.codemd_extra]
    out_dir = project.directory / ".codemd"
    if not runner.options.dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)
    if files:
        runner.run(
            ["codemd", "-D.codemd", *[relative_arg(path, project.directory) for path in files]],
            cwd=project.directory,
        )
    elif runner.options.dry_run:
        runner.run(["codemd", "-D.codemd", *globs], cwd=project.directory)
    elif not extra_groups:
        runner.log(f"{project.name}: no codemd inputs")
        return
    if runner.options.dry_run:
        for group in project.codemd_extra:
            runner.run(["codemd", "-D.codemd", *group], cwd=project.directory)
        return
    for group in extra_groups:
        if not group:
            continue
        runner.run(
            ["codemd", "-D.codemd", *[relative_arg(path, project.directory) for path in group]],
            cwd=project.directory,
        )


def render_docs(runner: Runner, project: Project) -> None:
    doc_dir = project.directory / "doc"
    quarto = doc_dir / "_quarto.yml"
    if not runner.options.dry_run and not quarto.is_file():
        runner.log(f"{project.name}: no doc/_quarto.yml, skipping")
        return
    runner.run(["quarto", "render"], cwd=doc_dir)


def elf_binaries(project: Project) -> list[Path]:
    bin_dir = project.directory / "bin"
    if not bin_dir.is_dir():
        return []
    elves: list[Path] = []
    for path in sorted(bin_dir.iterdir()):
        if not path.is_file():
            continue
        if path.suffix in {".bin", ".map", ".txt", ".hex"}:
            continue
        elves.append(path)
    return elves


def make_images(runner: Runner, project: Project) -> list[Path]:
    images: list[Path] = []
    script = project.directory / "build_images.sh"
    if script.is_file():
        runner.run(["alr", "-n", "exec", "--", "bash", "./build_images.sh"], cwd=project.directory)
        if not runner.options.dry_run:
            images.extend(sorted((project.directory / "bin").glob("*.bin")))
        return images

    objcopy = "arm-eabi-objcopy" if project.toolchain == "arm" else "objcopy"
    size_tool = "arm-eabi-size" if project.toolchain == "arm" else "size"
    elves = elf_binaries(project)
    if not elves and runner.options.dry_run:
        runner.run([objcopy, "-O", "binary", "bin/<elf>", "bin/<elf>.bin"], cwd=project.directory)
        return images
    if not elves:
        raise WorkflowError(f"{project.name}: no ELF binaries in {project.directory / 'bin'}")
    for elf in elves:
        binary = elf.with_suffix(elf.suffix + ".bin") if elf.suffix else Path(str(elf) + ".bin")
        runner.run([objcopy, "-O", "binary", str(elf.relative_to(project.directory)), str(binary.relative_to(project.directory))], cwd=project.directory)
        runner.run([size_tool, str(elf.relative_to(project.directory))], cwd=project.directory)
        images.append(binary)
    return images


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def collect_release(runner: Runner, projects: Sequence[Project]) -> Path:
    release_root = runner.catalog.root / runner.catalog.workspace.get("release_dir", "release")
    runner.log(f"+ collect release artifacts into {release_root}")
    if runner.options.dry_run:
        return release_root
    if release_root.exists():
        shutil.rmtree(release_root)
    release_root.mkdir(parents=True)
    manifest_lines = ["# stm32disco release artifacts", ""]
    checksum_lines: list[str] = []
    for project in projects:
        if project.kind == "library":
            continue
        dest = release_root / project.name.replace("/", "_")
        dest.mkdir(parents=True, exist_ok=True)
        bin_dir = project.directory / "bin"
        copied = 0
        if bin_dir.is_dir():
            for item in sorted(bin_dir.iterdir()):
                if item.is_file():
                    target = dest / item.name
                    shutil.copy2(item, target)
                    checksum_lines.append(f"{sha256_file(target)}  {target.relative_to(release_root)}")
                    copied += 1
        manifest_lines.append(f"{project.name}: {copied} file(s)")
    (release_root / "MANIFEST.txt").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")
    (release_root / "SHA256SUMS").write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")
    return release_root


def push_book_sources(runner: Runner) -> None:
    doc_top = runner.catalog.root / runner.catalog.workspace.get("doc", "Prj/99_doc")
    runner.log(f"+ mkdir -p {doc_top / '.codemd'}")
    if not runner.options.dry_run:
        (doc_top / ".codemd").mkdir(parents=True, exist_ok=True)
        (doc_top / "src").mkdir(parents=True, exist_ok=True)
    runner.run(
        [sys.executable, str(runner.catalog.root / "Prj" / "pushdoc.py"), "-D", str(doc_top)],
        cwd=runner.catalog.root / "Prj",
    )


def apply_to_projects(
    runner: Runner,
    names: Sequence[str],
    action,
    *,
    label: str,
) -> None:
    for name in names:
        project = runner.catalog.get(name)
        runner.log(f"=== {label} {project.name}")
        try:
            action(project)
        except (WorkflowError, OSError) as exc:
            runner.record_failure(project.name, exc)


def selected_names(catalog: Catalog, command: str, tokens: Sequence[str], options: Options) -> list[str]:
    names = resolve_names(catalog, tokens) if tokens else default_names(catalog, command)
    if command in {"build", "release", "images", "utils", "attic"}:
        names = expand_with_deps(catalog, names, options.skip_deps)
    elif command == "nanopb":
        # nanopb generation does not need a full rebuild of dependents, but
        # 11_sdcard still needs 10_light's generated C sources.
        expanded = expand_with_deps(catalog, names, options.skip_deps)
        names = [
            name
            for name in expanded
            if catalog.get(name).nanopb_protos and catalog.get(name).kind != "proto"
        ]
    elif command == "proto":
        # Independent precompilation of standardized .proto files. Dependents
        # such as 00_toolkit compile the generated C later with alr.
        expanded = expand_with_deps(catalog, names, options.skip_deps)
        names = [name for name in expanded if catalog.get(name).kind == "proto"]
        if not names:
            raise WorkflowError("no standardized proto projects matched")
    return names


def cmd_list(catalog: Catalog, tokens: Sequence[str]) -> int:
    names = resolve_names(catalog, tokens) if tokens else list(catalog.projects)
    for name in names:
        project = catalog.get(name)
        flags = [project.kind, project.toolchain]
        if project.kind == "proto":
            flags.append("proto")
        elif project.nanopb_protos:
            flags.append("nanopb")
        if project.images:
            flags.append("images")
        print(f"{project.name:24} {project.path.relative_to(catalog.root)}  ({', '.join(flags)})")
    return 0


def cmd_env(catalog: Catalog) -> int:
    env = workspace_env(catalog)
    for key in ("TOP", "PRJ", "COMMON", "TOOLKIT", "ADL", "NANOPBDIR", "UTILTOP", "DOCTOP"):
        print(f'export {key}="{env[key]}"')
    return 0


def build_parser() -> argparse.ArgumentParser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument(
        "-C",
        "--config",
        default=argparse.SUPPRESS,
        help="catalog file (default: workflow.toml in the repository root)",
    )
    shared.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print commands without running them",
    )
    shared.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print extra diagnostic detail",
    )
    shared.add_argument(
        "-k",
        "--keep-going",
        action="store_true",
        default=argparse.SUPPRESS,
        help="continue after a project fails (default: stop at the first failure)",
    )
    shared.add_argument(
        "--skip-deps",
        action="store_true",
        default=argparse.SUPPRESS,
        help="do not automatically include toolkit, nanopb, or GPR dependencies",
    )
    shared.add_argument(
        "--skip-nanopb",
        action="store_true",
        default=argparse.SUPPRESS,
        help="build against committed c_src/*.pb.[ch] without regenerating them",
    )

    parser = argparse.ArgumentParser(
        prog="workflow.py",
        parents=[shared],
        description=(
            "Unified stm32disco workflow: build Alire projects, precompile "
            "standardized .proto files, generate nanopb C sources, emit codemd "
            "listings, render docs, and collect release images."
        ),
    )
    parser.set_defaults(
        config=str(DEFAULT_CONFIG),
        dry_run=False,
        verbose=False,
        keep_going=False,
        skip_deps=False,
        skip_nanopb=False,
    )

    sub = parser.add_subparsers(dest="command", required=True)

    def add_dirs(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "dirs",
            nargs="*",
            help="project directory names (default: the catalog list for this command)",
        )

    add_dirs(sub.add_parser("build", help="build libraries and applications in dependency order"))
    add_dirs(sub.add_parser("codemd", help="generate .codemd listings for the selected projects"))
    add_dirs(sub.add_parser("docs", help="run quarto render in each selected project doc/ directory"))
    add_dirs(sub.add_parser("nanopb", help="generate nanopb C sources from messages/*.proto"))
    add_dirs(sub.add_parser("proto", help="precompile standardized Prj/00_common .proto files to nanopb C"))
    add_dirs(sub.add_parser("images", help="convert built ELFs to flashable .bin images"))
    add_dirs(sub.add_parser("release", help="build, create .bin images, and collect a release/ tree"))
    add_dirs(sub.add_parser("utils", help="build native host utilities into Prj/98_Utils/bin"))
    add_dirs(sub.add_parser("attic", help="build the optional attic 11_x projects"))
    add_dirs(sub.add_parser("list", help="list catalogued project directories"))
    sub.add_parser("env", help="print the workspace environment exports used by setup.sh")
    sub.add_parser("pushdoc", help="copy project docs and .codemd files into Prj/99_doc")
    sub.add_parser("ci-app", help="CI helper: build + codemd + pushdoc")
    return parser


def options_from_args(args: argparse.Namespace) -> Options:
    return Options(
        dry_run=getattr(args, "dry_run", False),
        verbose=getattr(args, "verbose", False),
        keep_going=getattr(args, "keep_going", False),
        skip_deps=getattr(args, "skip_deps", False),
        skip_nanopb=getattr(args, "skip_nanopb", False),
        config_path=Path(getattr(args, "config", DEFAULT_CONFIG)),
    )


def dispatch(args: argparse.Namespace) -> int:
    catalog = load_catalog(Path(getattr(args, "config", DEFAULT_CONFIG)))
    options = options_from_args(args)
    runner = Runner(catalog, options)

    if args.command == "list":
        return cmd_list(catalog, args.dirs)
    if args.command == "env":
        return cmd_env(catalog)
    if args.command == "pushdoc":
        push_book_sources(runner)
        return 1 if runner.failures else 0

    if args.command == "ci-app":
        build_names = selected_names(catalog, "build", [], options)
        apply_to_projects(runner, build_names, lambda project: build_project(runner, project), label="build")
        codemd_names = selected_names(catalog, "codemd", [], options)
        apply_to_projects(runner, codemd_names, lambda project: run_codemd(runner, project), label="codemd")
        push_book_sources(runner)
        return 1 if runner.failures else 0

    command = args.command
    tokens = getattr(args, "dirs", [])
    names = selected_names(catalog, command, tokens, options)

    if command in {"build", "utils", "attic"}:
        apply_to_projects(runner, names, lambda project: build_project(runner, project), label="build")
    elif command == "codemd":
        apply_to_projects(runner, names, lambda project: run_codemd(runner, project), label="codemd")
    elif command == "docs":
        apply_to_projects(runner, names, lambda project: render_docs(runner, project), label="docs")
    elif command == "nanopb":
        apply_to_projects(runner, names, lambda project: generate_nanopb(runner, project), label="nanopb")
    elif command == "proto":
        apply_to_projects(runner, names, lambda project: generate_nanopb(runner, project), label="proto")
    elif command == "images":
        apply_to_projects(runner, names, lambda project: make_images(runner, project), label="images")
    elif command == "release":
        apply_to_projects(runner, names, lambda project: build_project(runner, project), label="build")
        image_names = [name for name in names if catalog.get(name).kind != "library"]
        apply_to_projects(
            runner,
            image_names,
            lambda project: make_images(runner, project),
            label="images",
        )
        collect_release(runner, [catalog.get(name) for name in names])
    else:
        raise WorkflowError(f"unsupported command: {command}")

    if runner.failures:
        runner.log("Completed with failures:")
        for failure in runner.failures:
            runner.log(f"  {failure}")
        return 1
    return 0


GLOBAL_FLAGS = {
    "-n",
    "--dry-run",
    "-v",
    "--verbose",
    "-k",
    "--keep-going",
    "--skip-deps",
    "--skip-nanopb",
}
GLOBAL_OPTIONS = {"-C", "--config"}


def normalize_argv(argv: Sequence[str]) -> list[str]:
    """Allow global flags before or after the subcommand."""
    flags: list[str] = []
    rest: list[str] = []
    index = 0
    items = list(argv)
    while index < len(items):
        item = items[index]
        if item in GLOBAL_FLAGS:
            flags.append(item)
        elif item in GLOBAL_OPTIONS:
            flags.append(item)
            index += 1
            if index >= len(items):
                raise WorkflowError(f"{item} requires a value")
            flags.append(items[index])
        elif item.startswith("--config="):
            flags.append(item)
        else:
            rest.append(item)
        index += 1
    return flags + rest


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(normalize_argv(raw))
    except WorkflowError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        return dispatch(args)
    except WorkflowError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
