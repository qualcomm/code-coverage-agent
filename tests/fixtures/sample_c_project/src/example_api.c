// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include "example_api.h"

static int Internal_validate_descriptor(int descriptor) {
    return descriptor >= 0 ? descriptor : -1;
}

int ExampleApi_open(int descriptor) {
    return Internal_validate_descriptor(descriptor);
}

int ExampleApi_close(int descriptor) {
    return Internal_validate_descriptor(descriptor);
}
