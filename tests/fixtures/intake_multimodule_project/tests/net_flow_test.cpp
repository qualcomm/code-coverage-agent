// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include <gtest/gtest.h>
#include "helpers/net_helper.h"

TEST(NetFlow, Connects) {
    EXPECT_GE(NetHelper_connect("localhost"), 0);
}
