// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

extern "C" {
    fn Xl_close(handle: i32) -> i32;
}

fn Xl_flush() -> i32 {
    0
}

#[test]
fn closes() {
    unsafe {
        Xl_close(1);
    }
}

#[test]
fn flushes() {
    assert_eq!(Xl_flush(), 0);
}
