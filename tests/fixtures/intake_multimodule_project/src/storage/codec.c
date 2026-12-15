// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include "codec.h"

int Codec_reset(int handle)
{
    return handle >= 0 ? 0 : -1;
}

int Storage_codecFlush(int handle)
{
    return Codec_reset(handle);
}
