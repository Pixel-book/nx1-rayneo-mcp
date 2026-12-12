# SPDX-License-Identifier: Apache-2.0
"""Narrow, read-only ctypes calls to upstream libmdbx's documented public C API.

The database engine is libmdbx 0.13.12.15 (Apache-2.0). No Python binding is
vendored. Callers supply only isolated private snapshots, never the live DB.
"""
import ctypes as C
from pathlib import Path

NOT_FOUND = -30798
READ_ONLY = 0x20000
NO_SUBDIR = 0x4000
EXCLUSIVE = 0x400000
VALIDATION = 0x2000


class Value(C.Structure):
    _fields_ = [('base', C.c_void_p), ('length', C.c_size_t)]


def read_collection(path, name, max_rows=20000, library=None):
    library = library or Path(__file__).resolve().parent / 'lifelog_lib/libmdbx.so'
    lib = C.CDLL(str(library))
    pointer = C.c_void_p
    signatures = {
        'mdbx_env_create': [C.POINTER(pointer)],
        'mdbx_env_set_maxdbs': [pointer, C.c_uint],
        'mdbx_env_open': [pointer, C.c_char_p, C.c_uint, C.c_uint],
        'mdbx_txn_begin_ex': [pointer, pointer, C.c_uint, C.POINTER(pointer), pointer],
        'mdbx_dbi_open': [pointer, C.c_char_p, C.c_uint, C.POINTER(C.c_uint)],
        'mdbx_get': [pointer, C.c_uint, C.POINTER(Value), C.POINTER(Value)],
        'mdbx_cursor_open': [pointer, C.c_uint, C.POINTER(pointer)],
        'mdbx_cursor_get': [pointer, C.POINTER(Value), C.POINTER(Value), C.c_uint],
        'mdbx_cursor_close': [pointer],
        'mdbx_txn_abort': [pointer],
        'mdbx_env_close_ex': [pointer, C.c_bool],
    }
    for function, args in signatures.items():
        getattr(lib, function).argtypes = args
        getattr(lib, function).restype = None if function == 'mdbx_cursor_close' else C.c_int
    def check(code):
        if code != 0:
            raise RuntimeError('mdbx_read_failed:' + str(code))
    def value_bytes(value):
        if value.length > 100000 or value.length and not value.base:
            raise ValueError('mdbx_value_size_unsupported')
        return C.string_at(value.base, value.length)
    env, txn, cursor = pointer(), pointer(), pointer()
    try:
        check(lib.mdbx_env_create(C.byref(env)))
        check(lib.mdbx_env_set_maxdbs(env, 200))
        check(lib.mdbx_env_open(env, str(path).encode(), READ_ONLY | NO_SUBDIR | EXCLUSIVE | VALIDATION, 0o600))
        check(lib.mdbx_txn_begin_ex(env, None, READ_ONLY, C.byref(txn), None))
        info = C.c_uint()
        check(lib.mdbx_dbi_open(txn, b'_info', 0, C.byref(info)))
        key_buffer = C.create_string_buffer(name.encode())
        key, value = Value(C.cast(key_buffer, pointer), len(name.encode())), Value()
        check(lib.mdbx_get(txn, info, C.byref(key), C.byref(value)))
        schema = value_bytes(value)
        db = C.c_uint()
        check(lib.mdbx_dbi_open(txn, name.encode(), 0, C.byref(db)))
        check(lib.mdbx_cursor_open(txn, db, C.byref(cursor)))
        rows, operation = [], 0  # MDBX_FIRST, then MDBX_NEXT
        while True:
            key, value = Value(), Value()
            code = lib.mdbx_cursor_get(cursor, C.byref(key), C.byref(value), operation)
            if code == NOT_FOUND:
                break
            check(code)
            if len(rows) >= max_rows:
                raise ValueError('mdbx_row_limit_exceeded')
            rows.append((value_bytes(key), value_bytes(value)))
            operation = 8
        return schema, rows
    finally:
        if cursor:
            lib.mdbx_cursor_close(cursor)
        if txn:
            lib.mdbx_txn_abort(txn)
        if env:
            lib.mdbx_env_close_ex(env, True)
