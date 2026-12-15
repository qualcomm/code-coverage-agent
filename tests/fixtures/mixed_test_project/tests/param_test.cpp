// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include <gtest/gtest.h>
#include "../src/mixed_api.h"

class ParamFixture : public ::testing::TestWithParam<int> {};

TEST_P(ParamFixture, CallsC) {
    EXPECT_GT(Mixed_c(GetParam()), 0);
}

INSTANTIATE_TEST_SUITE_P(Values, ParamFixture, ::testing::Values(1, 2));

class OrphanFixture : public ::testing::TestWithParam<int> {};

TEST_P(OrphanFixture, NeverInstantiated) {
    EXPECT_GT(Mixed_f(GetParam()), 0);
}
