// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include <gtest/gtest.h>
#include "../src/mixed_api.h"

template <typename T>
class TypedFixture : public ::testing::Test {};

using Types = ::testing::Types<int, long>;
TYPED_TEST_SUITE(TypedFixture, Types);

TYPED_TEST(TypedFixture, CallsD) {
    EXPECT_EQ(Mixed_d(), 4);
}
