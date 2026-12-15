// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include "mixed_api.h"

int Mixed_a(int value) { return value; }
int Mixed_b(int value) { return value + 1; }
int Mixed_c(int value) { return value + 2; }
int Mixed_d(void) { return 4; }
int Mixed_e(void) { return 5; }
int Mixed_f(int value) { return value + 6; }
int Mixed_g(void) { return 7; }
int Mixed_internal(void) { return Mixed_g(); }
