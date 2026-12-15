// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include "../src/example_api.h"

int Test_ExampleApi_open(void) {
    return ExampleApi_open(7);
}

int Test_ExampleApi_close(void) {
    return ExampleApi_close(7);
}
