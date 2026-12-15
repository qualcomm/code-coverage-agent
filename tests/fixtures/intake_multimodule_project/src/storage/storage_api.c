// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include "storage_api.h"

int Storage_open(const char *path)
{
    return path ? 5 : -1;
}

int Storage_close(int handle)
{
    return handle == 5 ? 0 : -1;
}
