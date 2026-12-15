# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from textwrap import dedent

import pytest

from codecoverage_agent.codegraph import load_codegraph, read_call_edges
from codecoverage_agent.intake.bridges import _jni_mangle, find_bridges
from codecoverage_agent.intake.header_catalog import HeaderCatalogBuilder
from codecoverage_agent.snapshots import freeze_graph, source_manifest, verify_sources


def node(node_id, name, file_path, start, end=None, *, kind="function", qualified=None):
    return (node_id, kind, name, qualified or name, file_path, None, start, end or start)


def project(tmp_path: Path, files: dict[str, str], nodes, edges=()) -> Path:
    """Write ``files`` under ``tmp_path`` and a minimal CodeGraph db over ``nodes``.

    Node languages are left empty, so they come from the file suffix.
    """
    for relative, text in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(text).lstrip("\n"), encoding="utf-8")
    database = tmp_path / "graph.db"
    with closing(sqlite3.connect(database)) as connection:
        connection.executescript(
            """
            CREATE TABLE nodes (
                id TEXT, kind TEXT, name TEXT, qualified_name TEXT, file_path TEXT,
                language TEXT, start_line INTEGER, end_line INTEGER
            );
            CREATE TABLE edges (source TEXT, target TEXT, kind TEXT, line INTEGER);
            """
        )
        connection.executemany("INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)", nodes)
        connection.executemany(
            "INSERT INTO edges VALUES (?, ?, 'calls', NULL)", [tuple(edge) for edge in edges]
        )
        connection.commit()
    return database


def bridges(tmp_path: Path, files, nodes, edges=()):
    database = project(tmp_path, files, nodes, edges)
    return find_bridges(database, tmp_path, files)


def links(found) -> set[tuple[str, str, str, str]]:
    return {(edge.source, edge.target, edge.bridge, edge.confidence) for edge in found}


def test_jni_mangling_escapes_like_the_vm():
    assert _jni_mangle("com/my_app/Outer$Inner") == "com_my_1app_Outer_00024Inner"
    assert _jni_mangle("[Ljava/lang/String;") == "_3Ljava_lang_String_2"
    assert _jni_mangle("é") == "_000e9"


JNI_FILES = {
    "src/Outer.java": """
        package com.my_app;

        class Outer {
            static class Inner {
                native void go();
            }

            // native int fake();
        }
        """,
    "jni/outer.c": """
        void Java_com_my_1app_Outer_00024Inner_go(void *env, void *self)
        {
        }

        int Java_com_my_1app_Outer_fake(void *env, void *self)
        {
            return 0;
        }
        """,
}
JNI_NODES = [
    node("java:go", "go", "src/Outer.java", 5, kind="method"),
    node("c:go", "Java_com_my_1app_Outer_00024Inner_go", "jni/outer.c", 1, 3),
    node("c:fake", "Java_com_my_1app_Outer_fake", "jni/outer.c", 5, 8),
]


def test_jni_short_name_links_a_native_method(tmp_path: Path):
    found = bridges(tmp_path, JNI_FILES, JNI_NODES)
    # ``fake`` is only named in a comment, so nothing calls into its C function.
    assert links(found) == {("java:go", "c:go", "jni", "exact")}
    (edge,) = found
    assert (edge.evidence, edge.line, edge.provenance) == ("jni/outer.c:1", 5, "bridge/jni")


def test_codegraph_edge_is_never_duplicated(tmp_path: Path):
    assert bridges(tmp_path, JNI_FILES, JNI_NODES, [("java:go", "c:go")]) == []


def test_jni_overloads_need_the_signature_form(tmp_path: Path):
    files = {
        "src/p/Codec.java": """
            package p;

            class Codec {
                native int read(int value);
                native int read(long value);
                native int ping();
            }
            """,
        "jni/codec.c": """
            int Java_p_Codec_read__I(void *env, void *self, int value) { return value; }
            int Java_p_Codec_read__J(void *env, void *self, long value) { return 0; }
            int Java_p_Codec_ping__(void *env, void *self) { return 1; }
            """,
    }
    nodes = [
        node("java:read_i", "read", "src/p/Codec.java", 4, kind="method"),
        node("java:read_j", "read", "src/p/Codec.java", 5, kind="method"),
        node("java:ping", "ping", "src/p/Codec.java", 6, kind="method"),
        node("c:read_i", "Java_p_Codec_read__I", "jni/codec.c", 1),
        node("c:read_j", "Java_p_Codec_read__J", "jni/codec.c", 2),
        node("c:ping", "Java_p_Codec_ping__", "jni/codec.c", 3),
    ]
    found = bridges(tmp_path, files, nodes)
    # Source text cannot tell ``read(int)`` from ``read(long)``: both stay probable.
    assert links(found) == {
        ("java:ping", "c:ping", "jni", "exact"),
        ("java:read_i", "c:read_i", "jni", "probable"),
        ("java:read_i", "c:read_j", "jni", "probable"),
        ("java:read_j", "c:read_i", "jni", "probable"),
        ("java:read_j", "c:read_j", "jni", "probable"),
    }
    probable = [edge for edge in found if not edge.exact]
    assert {edge.candidates for edge in probable} == {("c:read_i", "c:read_j")}
    assert all(edge.provenance == "bridge-probable/jni" for edge in probable)


REGISTER_JAVA = {
    "src/com/example/Bridge.java": """
        package com.example;

        public class Bridge {
            static native int nativeOpen(int flags);
        }
        """,
    "src/com/example/Other.java": """
        package com.example;

        public class Other {
            static native int nativeOpen(int flags);
        }
        """,
}
REGISTER_C = """
    static int do_open(void *env, void *cls, int flags)
    {
        return flags;
    }

    static const JNINativeMethod methods[] = {
        {"nativeOpen", "(I)I", (void *)do_open},
    };

    int register_bridge(JNIEnv *env)
    {
        jclass cls = (*env)->FindClass(env, "com/example/Bridge");
        return (*env)->RegisterNatives(env, cls, methods, 1);
    }
    """
REGISTER_NODES = [
    node("java:bridge_open", "nativeOpen", "src/com/example/Bridge.java", 4, kind="method"),
    node("java:other_open", "nativeOpen", "src/com/example/Other.java", 4, kind="method"),
    node("c:do_open", "do_open", "jni/register.c", 1, 4),
    node("c:register", "register_bridge", "jni/register.c", 10, 14),
]


def test_register_natives_table_links_the_registered_class(tmp_path: Path):
    found = bridges(tmp_path, {**REGISTER_JAVA, "jni/register.c": REGISTER_C}, REGISTER_NODES)
    # ``do_open`` is file-local, which is fine: the table sits in the same file.
    assert links(found) == {("java:bridge_open", "c:do_open", "jni-register", "exact")}
    assert found[0].evidence == "jni/register.c:7"


def test_register_natives_without_find_class_is_probable(tmp_path: Path):
    source = REGISTER_C.replace('"com/example/Bridge"', "class_name")
    found = bridges(tmp_path, {**REGISTER_JAVA, "jni/register.c": source}, REGISTER_NODES)
    assert links(found) == {
        ("java:bridge_open", "c:do_open", "jni-register", "probable"),
        ("java:other_open", "c:do_open", "jni-register", "probable"),
    }


def test_c_calls_rust_exports(tmp_path: Path):
    files = {
        "rs/lib.rs": """
            #[export_name = "xl_sum"]
            pub extern "C" fn sum_impl(a: i32, b: i32) -> i32 {
                a + b
            }

            #[unsafe(no_mangle)]
            pub unsafe extern "C" fn xl_twice(a: i32) -> i32 {
                a * 2
            }

            #[no_mangle]
            pub extern "C" fn xl_shadowed() {}
            """,
        "src/use.c": """
            int xl_sum(int a, int b);
            int xl_twice(int a);

            void xl_shadowed(void) {}

            int compute(void)
            {
                // xl_twice(9);
                xl_shadowed();
                return xl_sum(1, 2) + xl_twice(3);
            }
            """,
    }
    nodes = [
        node("rust:sum", "sum_impl", "rs/lib.rs", 2, 4),
        node("rust:twice", "xl_twice", "rs/lib.rs", 7, 9),
        node("rust:shadowed", "xl_shadowed", "rs/lib.rs", 12),
        node("c:shadowed", "xl_shadowed", "src/use.c", 4),
        node("c:compute", "compute", "src/use.c", 6, 11),
    ]
    found = bridges(tmp_path, files, nodes)
    # A C definition of the same name wins over the Rust export.
    assert links(found) == {
        ("c:compute", "rust:sum", "rust-export", "exact"),
        ("c:compute", "rust:twice", "rust-export", "exact"),
    }
    assert {edge.line for edge in found} == {10}


RUST_FFI = {
    "rs/ffi.rs": """
        extern "C" {
            fn helper(x: i32) -> i32;
            fn twin() -> i32;
            #[link_name = "real_name"]
            fn alias() -> i32;
        }

        pub fn run() -> i32 {
            unsafe { helper(1) + twin() + alias() }
        }
        """,
    "src/a.c": """
        static int helper(int x) { return x; }
        int twin(void) { return 1; }
        int real_name(void) { return 3; }
        """,
    "src/b.c": """
        int twin(void) { return 2; }
        """,
}
RUST_FFI_NODES = [
    node("rust:run", "run", "rs/ffi.rs", 8, 10),
    node("c:helper", "helper", "src/a.c", 1),
    node("c:twin_a", "twin", "src/a.c", 2),
    node("c:real", "real_name", "src/a.c", 3),
    node("c:twin_b", "twin", "src/b.c", 1),
]


def test_rust_extern_block_links_to_c(tmp_path: Path):
    found = bridges(tmp_path, RUST_FFI, RUST_FFI_NODES)
    # A ``static`` C function is never chosen; two public ``twin``s are a guess.
    assert links(found) == {
        ("rust:run", "c:real", "rust-extern", "exact"),
        ("rust:run", "c:twin_a", "rust-extern", "probable"),
        ("rust:run", "c:twin_b", "rust-extern", "probable"),
    }


def test_rust_function_of_the_same_name_shadows_the_c_one(tmp_path: Path):
    files = {
        **RUST_FFI,
        "rs/local.rs": """
            pub fn alias() -> i32 {
                7
            }
            """,
    }
    nodes = [*RUST_FFI_NODES, node("rust:alias", "alias", "rs/local.rs", 1, 3)]
    found = {(edge.target, edge.confidence) for edge in bridges(tmp_path, files, nodes)}
    assert ("c:real", "probable") in found


def test_output_is_sorted_and_repeatable(tmp_path: Path):
    database = project(tmp_path, RUST_FFI, RUST_FFI_NODES)
    first = find_bridges(database, tmp_path, RUST_FFI)
    assert first == sorted(first)
    assert find_bridges(database, tmp_path, sorted(RUST_FFI, reverse=True)) == first


def test_c_only_build_has_no_links(tmp_path: Path):
    messages: list[str] = []
    files = {"src/a.c": RUST_FFI["src/a.c"]}
    database = project(tmp_path, files, RUST_FFI_NODES[1:4])
    assert find_bridges(database, tmp_path, files, progress=messages.append) == []
    assert messages == []


def test_cpython_method_table(tmp_path: Path):
    files = {
        "src/ext.c": """
            static PyObject *py_reset(PyObject *self, PyObject *args)
            {
                return NULL;
            }

            static PyMethodDef Methods[] = {
                {"reset", (PyCFunction)py_reset, METH_VARARGS, "Reset."},
                {NULL, NULL, 0, NULL},
            };

            static struct PyModuleDef module = {PyModuleDef_HEAD_INIT, "pkg.native", NULL, -1, Methods};
            """,
        "tests/check.py": """
            from pkg import native as nat


            def check():
                nat.reset()
                nat.unknown()
            """,
    }
    nodes = [
        node("c:py_reset", "py_reset", "src/ext.c", 1, 4),
        node("py:check", "check", "tests/check.py", 4, 6),
    ]
    found = bridges(tmp_path, files, nodes)
    assert links(found) == {("py:check", "c:py_reset", "cpython", "exact")}
    assert (found[0].evidence, found[0].line) == ("src/ext.c:7", 5)


def test_pybind11_and_ctypes(tmp_path: Path):
    files = {
        "src/bind.cpp": """
            int add_impl(int a, int b) { return a + b; }

            PYBIND11_MODULE(fastmod, m) {
                m.def("add", &add_impl);
            }
            """,
        "src/lib.c": """
            int Xl_open(int flags) { return flags; }
            """,
        "tests/use_fast.py": """
            from fastmod import add as plus
            import ctypes

            lib = ctypes.CDLL("libxl.so")


            def check():
                # plus(0, 0)
                assert plus(1, 2) == 3
                lib.Xl_open(1)
            """,
    }
    nodes = [
        node("cpp:add", "add_impl", "src/bind.cpp", 1),
        node("c:open", "Xl_open", "src/lib.c", 1),
        node("py:check", "check", "tests/use_fast.py", 7, 10),
    ]
    found = bridges(tmp_path, files, nodes)
    # A ``ctypes`` library is loaded by file name, so its functions are a guess.
    assert links(found) == {
        ("py:check", "cpp:add", "pybind11", "exact"),
        ("py:check", "c:open", "ctypes", "probable"),
    }
    assert {edge.bridge: edge.line for edge in found} == {"pybind11": 9, "ctypes": 10}


def test_python_drives_java(tmp_path: Path):
    files = {
        "src/com/example/Tool.java": """
            package com.example;

            public class Tool {
                public static int run(int value) {
                    return value;
                }

                public static int run() {
                    return 0;
                }

                public static int once() {
                    return 1;
                }

                public static void main(String[] args) {
                }
            }
            """,
        "tests/jvm_check.py": """
            import subprocess
            from jpype import JClass


            def drive(gateway):
                gateway.jvm.com.example.Tool.once()
                Tool = JClass("com.example.Tool")
                Tool.run(1)
                subprocess.run(["java", "-jar", "tool.jar"])
                subprocess.run("java -cp build com.example.Tool", shell=True)
            """,
    }
    nodes = [
        node("java:run_1", "run", "src/com/example/Tool.java", 4, 6, kind="method"),
        node("java:run_0", "run", "src/com/example/Tool.java", 8, 10, kind="method"),
        node("java:once", "once", "src/com/example/Tool.java", 12, 14, kind="method"),
        node("java:main", "main", "src/com/example/Tool.java", 16, 17, kind="method"),
        node("py:drive", "drive", "tests/jvm_check.py", 5, 10),
    ]
    found = bridges(tmp_path, files, nodes)
    # ``-jar`` names no class in source, so only the ``-cp`` command links.
    assert links(found) == {
        ("py:drive", "java:once", "py4j", "exact"),
        ("py:drive", "java:run_1", "jpype", "probable"),
        ("py:drive", "java:run_0", "jpype", "probable"),
        ("py:drive", "java:main", "subprocess-java", "probable"),
    }


def test_header_catalog_ignores_other_languages():
    rows = [
        {"id": "c", "kind": "function", "language": "c", "file_path": "src/a.c"},
        {"id": "cpp", "kind": "method", "language": "cpp", "file_path": "src/a.cpp"},
        {"id": "unknown", "kind": "function", "language": None, "file_path": "src/b.c"},
        {"id": "rust", "kind": "function", "language": "rust", "file_path": "src/a.rs"},
        {"id": "java", "kind": "method", "language": "java", "file_path": "src/A.java"},
    ]
    eligible = HeaderCatalogBuilder._eligible_graph_nodes(rows, ("src",), ())
    assert [row["id"] for row in eligible] == ["c", "cpp", "unknown"]


def test_snapshot_keeps_links_and_stays_content_addressed(tmp_path: Path):
    root = tmp_path / "build"
    root.mkdir()
    database = project(root, RUST_FFI, RUST_FFI_NODES)
    sources = source_manifest(root)
    found = find_bridges(database, root, sources)
    data = tmp_path / "data"
    first = freeze_graph(database, data, root, sources, found)
    assert freeze_graph(database, data, root, sources, list(reversed(found))) == first
    assert freeze_graph(database, data, root, sources)[0] != first[0]

    snapshot = first[1]
    # The source db had no provenance column; the snapshot gains one for the links.
    assert set(read_call_edges(snapshot)) == {("rust:run", "c:real")}
    edges = {edge.target: edge for edge in load_codegraph(snapshot).edges}
    assert edges["c:real"].provenance == "bridge/rust-extern"
    assert edges["c:twin_a"].provenance == "bridge-probable/rust-extern"
    assert edges["c:twin_a"].metadata["candidates"] == ["c:twin_a", "c:twin_b"]
    assert edges["c:real"].metadata["evidence"] == "rs/ffi.rs:9"


def test_editing_a_rust_or_java_file_changes_the_inputs(tmp_path: Path):
    project(tmp_path, {**RUST_FFI, **JNI_FILES}, [])
    expected = source_manifest(tmp_path)
    assert {"rs/ffi.rs", "src/Outer.java"} <= set(expected)
    (tmp_path / "rs" / "ffi.rs").write_text("pub fn run() {}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="rs/ffi.rs"):
        verify_sources(tmp_path, expected)
