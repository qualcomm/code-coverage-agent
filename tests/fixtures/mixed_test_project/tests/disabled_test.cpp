// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include <gtest/gtest.h>
#include "../src/mixed_api.h"

TEST(MixedDisabled, DISABLED_CallsE) {
    EXPECT_EQ(Mixed_e(), 5);
}
