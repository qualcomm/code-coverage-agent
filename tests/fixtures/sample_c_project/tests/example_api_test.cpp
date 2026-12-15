// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include <gtest/gtest.h>
#include "../src/example_api.h"

TEST(ExampleApi, Open) {
    ExampleApi_open(7);
}

TEST(ExampleApi, Close) {
    ExampleApi_close(7);
}
