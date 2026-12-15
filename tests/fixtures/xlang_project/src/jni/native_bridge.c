// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include "../public_api.h"

int Java_com_example_xlang_NativeBridge_nativeOpen(void *env, void *cls, int flags)
{
    return Xl_open(flags);
}

int Java_com_example_xlang_NativeBridge_nativeStatus(void *env, void *cls)
{
    return Xl_status();
}
