"""WP-9101 Task 1D: directory-pruning fix, game/scientific/DevOps/web indexing,
extensionless files, max_code_bytes guard, engine cache & binary exclusions.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pedacito import checkpoints, index as index_mod, select  # noqa: E402
from pedacito.config import Config  # noqa: E402
from pedacito.select import CODE_EXTS, REFERENCE_EXTS, Matcher  # noqa: E402


def _w(root: Path, rel: str, text: str = "x = 1\n") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _wb(root: Path, rel: str, data: bytes) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


# ---------------------------------------------------------------------------
# 1. Matcher.prunable_dir() & unanchored .gitignore negations
# ---------------------------------------------------------------------------

def test_unanchored_gitignore_negation_still_prunes_caches_and_vcs(
        tmp_path, monkeypatch):
    _w(tmp_path, ".gitignore", "*.env\n!.env.example\n!.gitkeep\n")
    _w(tmp_path, "src/app.py", "def main():\n    return 1\n")
    _w(tmp_path, ".env.example", "API_KEY=placeholder\n")
    _w(tmp_path, ".git/objects/aa/bb.py", "x = 1\n")
    _w(tmp_path, "node_modules/pkg/index.js", "export const x = 1;\n")
    _w(tmp_path, ".pedacito/checkpoints/snapshots/cp_1/app.py", "x = 1\n")
    _w(tmp_path, ".godot/imported/mesh.gd", "extends Node\n")
    _w(tmp_path, "dist/bundle.js", "var a=1;\n")
    _w(tmp_path, "build/out.py", "x = 1\n")

    matcher = Matcher.from_files(tmp_path)
    for d in (".git", ".git/objects", "node_modules", ".pedacito",
              ".pedacito/checkpoints", ".godot", "dist", "build"):
        assert matcher.prunable_dir(d) is True, d
    assert matcher.prunable_dir("src") is False

    visited: list[str] = []
    real_iterdir = Path.iterdir

    def spy_iterdir(self: Path):
        visited.append(self.name)
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", spy_iterdir)
    selected = select.select([str(tmp_path)], tmp_path, matcher,
                             CODE_EXTS | REFERENCE_EXTS)
    rels = {f.resolve().relative_to(tmp_path.resolve()).as_posix()
            for f in selected}

    assert rels == {"src/app.py", ".env.example"}
    for forbidden in (".git", "objects", "node_modules", "pkg",
                      ".pedacito", "snapshots", ".godot", "imported",
                      "dist", "build"):
        assert forbidden not in visited, visited

    ws_files = set(select._workspace_files(tmp_path))
    assert "src/app.py" in ws_files
    assert not any(f.startswith((
        ".git/", "node_modules/", ".pedacito/", ".godot/", "dist/", "build/"
    )) for f in ws_files)


def test_explicit_directory_targeted_negations_are_honored(tmp_path):
    _w(tmp_path, ".gitignore", "!.env.example\n")
    _w(tmp_path, ".pedacitoignore",
       "!.godot/exported/\n!.pedacito/custom/\n!node_modules/my_pkg/\n!dist/keep.js\n")
    _w(tmp_path, ".godot/exported/helper.gd", "extends Node\n")
    _w(tmp_path, ".godot/shader_cache/junk.gd", "extends Node\n")
    _w(tmp_path, ".pedacito/custom/note.md", "# custom\n")
    _w(tmp_path, ".pedacito/checkpoints/snapshots/s1/a.py", "x = 1\n")
    _w(tmp_path, "node_modules/my_pkg/index.js", "export const ok = true;\n")
    _w(tmp_path, "node_modules/other/index.js", "export const no = false;\n")
    _w(tmp_path, "dist/keep.js", "export const keep = 1;\n")
    _w(tmp_path, "dist/drop.js", "export const drop = 2;\n")

    matcher = Matcher.from_files(tmp_path)
    assert matcher.prunable_dir(".godot") is False
    assert matcher.prunable_dir(".godot/exported") is False
    assert matcher.prunable_dir(".godot/shader_cache") is True
    assert matcher.prunable_dir(".pedacito") is False
    assert matcher.prunable_dir(".pedacito/custom") is False
    assert matcher.prunable_dir(".pedacito/checkpoints") is True
    assert matcher.prunable_dir("node_modules") is False
    assert matcher.prunable_dir("node_modules/my_pkg") is False
    assert matcher.prunable_dir("node_modules/other") is True
    assert matcher.prunable_dir("dist") is False

    selected = select.select([str(tmp_path)], tmp_path, matcher,
                             CODE_EXTS | REFERENCE_EXTS)
    rels = {f.resolve().relative_to(tmp_path.resolve()).as_posix()
            for f in selected}
    assert ".godot/exported/helper.gd" in rels
    assert ".godot/shader_cache/junk.gd" not in rels
    assert ".pedacito/custom/note.md" in rels
    assert ".pedacito/checkpoints/snapshots/s1/a.py" not in rels
    assert "node_modules/my_pkg/index.js" in rels
    assert "node_modules/other/index.js" not in rels
    assert "dist/keep.js" in rels
    assert "dist/drop.js" not in rels


def test_matcher_verdict_reverse_short_circuit_last_match_wins():
    m = Matcher(["*.log", "!important.log", "important.log", "*.tmp", "!keep.tmp"])
    assert m.excluded("app.log") is True
    assert m.excluded("important.log") is True
    assert m.excluded("scratch.tmp") is True
    assert m.excluded("keep.tmp") is False
    assert m.excluded("src/app.py") is False


def test_select_checks_suffix_before_resolve(tmp_path, monkeypatch):
    _w(tmp_path, "src/app.py", "x = 1\n")
    _w(tmp_path, "assets/sprite.png", "not-png")

    resolved_names: list[str] = []
    real_resolve = Path.resolve

    def spy_resolve(self: Path, *args, **kwargs):
        resolved_names.append(self.name)
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", spy_resolve)
    matcher = Matcher.from_files(tmp_path)
    selected = select.select([str(tmp_path)], tmp_path, matcher, {".py"})
    rels = [f.name for f in selected]
    assert rels == ["app.py"]
    assert "sprite.png" not in resolved_names


# ---------------------------------------------------------------------------
# 2. Godot (G1), Unity (G3), Physics (P1), Web/DevOps, Extensionless
# ---------------------------------------------------------------------------

def test_godot_project_indexes_gd_tscn_and_ignores_godot_cache(tmp_path):
    _w(tmp_path, "scripts/player.gd",
       "extends CharacterBody2D\nsignal health_changed(new_value: int)\n")
    _w(tmp_path, "scenes/main.tscn",
       '[gd_scene format=3]\n[connection signal="health_changed" from="Player" to="HUD" method="_on_health"]\n')
    _w(tmp_path, "shaders/water.gdshader", "shader_type spatial;\nvoid fragment() {}\n")
    _w(tmp_path, "resources/theme.tres", "[gd_resource type=\"Theme\"]\n")
    _w(tmp_path, ".godot/editor/cache.gd", "extends Node\n")

    idx = index_mod.build([str(tmp_path)], Config(), client=None,
                          summarise=False, root=tmp_path, verbose=False)
    files = set(idx.files)
    assert {"scripts/player.gd", "scenes/main.tscn",
            "shaders/water.gdshader", "resources/theme.tres"} <= files
    assert not any(f.startswith(".godot/") for f in files)
    assert any("health_changed" in c.source for c in idx.in_file("scripts/player.gd"))
    assert any("health_changed" in c.source for c in idx.in_file("scenes/main.tscn"))


def test_unity_text_assets_indexed_and_binary_or_cache_skipped(tmp_path):
    _w(tmp_path, "Assets/Scripts/Player.cs",
       "public class Player { public int maxHealth = 100; }\n")
    _w(tmp_path, "Assets/Scenes/Level1.unity",
       "%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n--- !u!114 &123\nMonoBehaviour:\n  maxHealth: 100\n")
    _w(tmp_path, "Assets/Prefabs/Hero.prefab",
       "%YAML 1.1\n--- !u!1 &456\nGameObject:\n  m_Name: Hero\n")
    _w(tmp_path, "Assets/Scripts/Player.cs.meta",
       "fileFormatVersion: 2\nguid: abcdef0123456789\n")
    _w(tmp_path, "Assets/Data/Config.asset",
       "%YAML 1.1\n--- !u!114 &789\nMonoBehaviour:\n  speed: 5\n")
    _wb(tmp_path, "Assets/Data/BakedMesh.asset",
        b"UnityFS\x00\x00\x01\x02binary-blob-payload")
    _w(tmp_path, "Library/ScriptAssemblies/Player.cs", "class Cached {}\n")
    _w(tmp_path, "Temp/temp_scene.unity", "%YAML 1.1\n")
    _w(tmp_path, "Obj/Debug/out.cs", "class Obj {}\n")

    idx = index_mod.build([str(tmp_path)], Config(), client=None,
                          summarise=False, root=tmp_path, verbose=False)
    files = set(idx.files)
    assert {
        "Assets/Scripts/Player.cs",
        "Assets/Scenes/Level1.unity",
        "Assets/Prefabs/Hero.prefab",
        "Assets/Scripts/Player.cs.meta",
        "Assets/Data/Config.asset",
    } <= files
    assert "Assets/Data/BakedMesh.asset" not in files
    assert not any(f.startswith(("Library/", "Temp/", "Obj/")) for f in files)


def test_physics_fortran_latex_bib_and_extended_languages(tmp_path):
    _w(tmp_path, "solver/constants.f90",
       "module constants\n  real(8), parameter :: ALPHA_FS = 7.2973525693d-3\nend module\n")
    _w(tmp_path, "solver/legacy.f", "      SUBROUTINE STEP()\n      END\n")
    _w(tmp_path, "solver/grid.f95", "program grid\nend program\n")
    _w(tmp_path, "docs/methods.tex",
       "\\section{Methods}\nWe set $\\alpha = 7.2973525693 \\times 10^{-3}$ \\cite{codata2022}.\n")
    _w(tmp_path, "docs/refs.bib",
       "@article{codata2022,\n  title={CODATA Recommended Values},\n  year={2022}\n}\n")
    _w(tmp_path, "scripts/analysis.R", "alpha <- 0.007297\n")
    _w(tmp_path, "scripts/plot.r", "beta <- 1.0\n")
    _w(tmp_path, "kernels/step.cu", "__global__ void step(float* x) {}\n")
    _w(tmp_path, "kernels/step.cuh", "#pragma once\n__device__ float f();\n")
    _w(tmp_path, "scripts/fit.jl", "fit(x) = x^2\n")
    _w(tmp_path, "web/App.vue", "<template><div>hi</div></template>\n")
    _w(tmp_path, "web/Card.svelte", "<script>let x = 1;</script>\n")
    _w(tmp_path, "web/Page.astro", "---\nconst title = 'Hi';\n---\n")
    _w(tmp_path, "web/theme.scss", "$fg: #111;\nbody { color: $fg; }\n")
    _w(tmp_path, "web/base.less", "@bg: #fff;\n")
    _w(tmp_path, "infra/main.tf", "resource \"null_resource\" \"x\" {}\n")
    _w(tmp_path, "infra/app.hcl", "locals { env = \"dev\" }\n")
    _w(tmp_path, "api/service.proto", "syntax = \"proto3\";\nmessage Ping {}\n")
    _w(tmp_path, "api/schema.graphql", "type Query { ping: String! }\n")
    _w(tmp_path, "db/schema.prisma", "model User { id Int @id }\n")
    _w(tmp_path, "shaders/comp.glsl", "void main() {}\n")
    _w(tmp_path, "shaders/v.vert", "void main() {}\n")
    _w(tmp_path, "shaders/f.frag", "void main() {}\n")
    _w(tmp_path, "shaders/compute.wgsl", "@compute fn main() {}\n")
    _w(tmp_path, "shaders/ps.hlsl", "float4 main() : SV_Target { return 0; }\n")
    _w(tmp_path, "mobile/main.dart", "void main() {}\n")
    _w(tmp_path, "sys/main.zig", "pub fn main() void {}\n")
    _w(tmp_path, "beam/app.ex", "defmodule App do end\n")
    _w(tmp_path, "beam/mix.exs", "defmodule MixProject do end\n")
    _w(tmp_path, "fp/Main.hs", "main :: IO ()\nmain = putStrLn \"hi\"\n")
    _w(tmp_path, "fp/main.ml", "let () = print_endline \"hi\"\n")
    _w(tmp_path, "ops/build.ps1", "function Invoke-Build { Write-Output 'ok' }\n")
    _w(tmp_path, "ops/run.bash", "run_it() {\n  echo ok\n}\n")
    _w(tmp_path, "ops/env.zsh", "set_env() {\n  export X=1\n}\n")
    _w(tmp_path, "ops/task.ksh", "echo ksh\n")
    _w(tmp_path, "ops/win.bat", "@echo off\n")
    _w(tmp_path, "cmake/deps.cmake", "find_package(Threads REQUIRED)\n")
    _w(tmp_path, "config/plugin.xml", "<plugin name=\"test\"/>\n")
    _w(tmp_path, "assets/icon.svg", "<svg xmlns=\"http://www.w3.org/2000/svg\"/>\n")

    idx = index_mod.build([str(tmp_path)], Config(), client=None,
                          summarise=False, root=tmp_path, verbose=False)
    files = set(idx.files)
    expected = {
        "solver/constants.f90", "solver/legacy.f", "solver/grid.f95",
        "docs/methods.tex", "docs/refs.bib",
        "scripts/analysis.R", "scripts/plot.r",
        "kernels/step.cu", "kernels/step.cuh", "scripts/fit.jl",
        "web/App.vue", "web/Card.svelte", "web/Page.astro",
        "web/theme.scss", "web/base.less",
        "infra/main.tf", "infra/app.hcl",
        "api/service.proto", "api/schema.graphql", "db/schema.prisma",
        "shaders/comp.glsl", "shaders/v.vert", "shaders/f.frag",
        "shaders/compute.wgsl", "shaders/ps.hlsl",
        "mobile/main.dart", "sys/main.zig", "beam/app.ex", "beam/mix.exs",
        "fp/Main.hs", "fp/main.ml",
        "ops/build.ps1", "ops/run.bash", "ops/env.zsh", "ops/task.ksh",
        "ops/win.bat", "cmake/deps.cmake", "config/plugin.xml", "assets/icon.svg",
    }
    assert expected <= files
    assert any("ALPHA_FS" in c.source for c in idx.in_file("solver/constants.f90"))
    assert any("codata2022" in c.source for c in idx.in_file("docs/methods.tex"))
    assert any("CODATA" in c.source for c in idx.in_file("docs/refs.bib"))


def test_extensionless_build_files_and_extra_extensions(tmp_path):
    _w(tmp_path, "Dockerfile", "FROM python:3.11-slim\nRUN echo ok\n")
    _w(tmp_path, "Makefile", "all:\n\tpython -m pytest\n")
    _w(tmp_path, "CMakeLists.txt", "cmake_minimum_required(VERSION 3.20)\n")
    _w(tmp_path, "Justfile", "test:\n\tpytest -q\n")

    # Default CODE_EXTS selection includes Dockerfile, Makefile, CMakeLists.txt
    matcher = Matcher.from_files(tmp_path)
    selected = select.select([str(tmp_path)], tmp_path, matcher, CODE_EXTS)
    rels = {f.resolve().relative_to(tmp_path.resolve()).as_posix()
            for f in selected}
    assert {"Dockerfile", "Makefile", "CMakeLists.txt"} <= rels
    assert "Justfile" not in rels

    # extra_extensions supports custom extensionless names too
    cfg = Config()
    cfg.extra_extensions = ("Justfile",)
    idx = index_mod.build([str(tmp_path)], cfg, client=None,
                          summarise=False, root=tmp_path, verbose=False)
    assert {"Dockerfile", "Makefile", "CMakeLists.txt", "Justfile"} <= set(idx.files)


# ---------------------------------------------------------------------------
# 3. max_code_bytes guard on multi-MB generated .js/.py bundles
# ---------------------------------------------------------------------------

def test_max_code_bytes_skips_ast_and_treesitter_on_generated_bundle(
        tmp_path, monkeypatch):
    _w(tmp_path, "src/small.js", "export function ok() { return 1; }\n")
    # Multi-MB single-line minified generated bundle (> DEFAULT_MAX_CODE_BYTES)
    big_js = "var _bundle=" + ("a+b+" * 600_000) + "0;\n"
    assert len(big_js.encode("utf-8")) > 2_000_000
    _w(tmp_path, "src/generated.js", big_js)

    parsed_files: list[str] = []
    from pedacito import chunker_ts
    real_chunk_ts = chunker_ts.chunk_file_ts

    def spy_chunk_ts(rel, src, suffix, *args, **kwargs):
        parsed_files.append(rel)
        return real_chunk_ts(rel, src, suffix, *args, **kwargs)

    monkeypatch.setattr(chunker_ts, "chunk_file_ts", spy_chunk_ts)

    idx = index_mod.build([str(tmp_path)], Config(), client=None,
                          summarise=False, root=tmp_path, verbose=False)
    assert "src/small.js" in idx.files
    assert "src/generated.js" in idx.files
    assert "src/small.js" in parsed_files
    assert "src/generated.js" not in parsed_files
    chunks = idx.in_file("src/generated.js")
    assert len(chunks) == 1
    assert chunks[0].kind == "reference"
    assert "too large to index" in chunks[0].signature


# ---------------------------------------------------------------------------
# 4. Checkpoints: engine caches, binary/parquet exclusions, content_addressed
# ---------------------------------------------------------------------------

def test_checkpoints_exclude_engine_caches_and_large_ml_parquet_binaries(tmp_path):
    _w(tmp_path, "etl/transform.py", "def run():\n    return 42\n")
    # Multi-MB Parquet shard (> MAX_BINARY_BYTES) + engine cache dirs
    _wb(tmp_path, "data/shard_000.parquet",
        b"PAR1" + b"A" * (checkpoints.MAX_BINARY_BYTES + 100))
    _wb(tmp_path, "models/weights.safetensors",
        b"HEADER" + b"B" * (checkpoints.MAX_BINARY_BYTES + 100))
    _wb(tmp_path, "assets/mesh.uasset",
        b"UE4" + b"C" * (checkpoints.MAX_BINARY_BYTES + 100))
    for cache_dir in ("Library", "Temp", "Obj", "Intermediate", "Saved",
                      "DerivedDataCache", "Binaries", ".godot"):
        _w(tmp_path, f"{cache_dir}/cache.txt", "cached\n")

    for ext in (".uasset", ".fbx", ".glb", ".dds", ".ktx2", ".h5", ".hdf5",
                ".nc", ".npy", ".npz", ".fits", ".vtk", ".safetensors",
                ".gguf", ".pt", ".pth", ".ckpt", ".onnx", ".parquet", ".arrow"):
        assert ext in checkpoints.BINARY_EXTS, ext

    tracked = dict(checkpoints.iter_workspace_files(tmp_path))
    assert "etl/transform.py" in tracked
    assert "data/shard_000.parquet" not in tracked
    assert "models/weights.safetensors" not in tracked
    assert "assets/mesh.uasset" not in tracked
    for cache_dir in ("Library", "Temp", "Obj", "Intermediate", "Saved",
                      "DerivedDataCache", "Binaries", ".godot"):
        assert f"{cache_dir}/cache.txt" not in tracked


def test_checkpoint_content_addressed_dedup_and_restore(tmp_path):
    _w(tmp_path, "a.py", "v1\n")
    cp1 = checkpoints.create_checkpoint(tmp_path, "first", content_addressed=True)
    assert not checkpoints.snapshot_dir(tmp_path, cp1["id"]).is_dir()
    manifest1 = json.loads(
        checkpoints.snapshot_manifest_path(tmp_path, cp1["id"]).read_text(
            encoding="utf-8"))
    assert manifest1["storage"] == "content_addressed"

    _w(tmp_path, "a.py", "v2\n")
    cp2 = checkpoints.create_checkpoint(tmp_path, "second", content_addressed=True)
    assert cp2["parent_id"] == cp1["id"]

    res = checkpoints.restore_checkpoint(tmp_path, cp1["id"])
    assert res["ok"] is True
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "v1\n"
