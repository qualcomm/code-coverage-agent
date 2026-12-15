// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

extern "C" {
    fn Xl_digest_finish(value: i32) -> i32;
}

#[no_mangle]
pub extern "C" fn xl_rs_digest(value: i32) -> i32 {
    unsafe { Xl_digest_finish(value * 31) }
}
