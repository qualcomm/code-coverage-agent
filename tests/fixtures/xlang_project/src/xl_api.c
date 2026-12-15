// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include "public_api.h"

int Xl_open(int flags) { return flags + 1; }
int Xl_close(int handle) { return handle - 1; }
int Xl_digest_finish(int value) { return value ^ 7; }
int Xl_reset(void) { return 0; }
int Xl_status(void) { return 2; }
int Xl_flush(void) { return 3; }
