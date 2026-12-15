// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include <gtest/gtest.h>
#include "../net_socket.h"
#include "net_test_fixture.h"

TEST(NetSocket, Close) {
    EXPECT_EQ(Net_close(NetTest_makeHandle()), 0);
}
