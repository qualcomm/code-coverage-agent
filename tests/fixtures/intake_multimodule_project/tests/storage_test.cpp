// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include <gtest/gtest.h>
#include "../src/storage/storage_api.h"

TEST(Storage, Open) {
    EXPECT_GE(Storage_open("/tmp/fixture.bin"), 0);
}
