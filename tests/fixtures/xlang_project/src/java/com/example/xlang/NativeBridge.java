// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

package com.example.xlang;

public final class NativeBridge {
    private static native int nativeOpen(int flags);

    private static native int nativeStatus();

    public static int open(int flags) {
        return nativeOpen(flags);
    }

    public static int status() {
        return nativeStatus();
    }
}
