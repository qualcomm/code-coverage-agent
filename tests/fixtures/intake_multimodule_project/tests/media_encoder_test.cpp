// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include <gtest/gtest.h>
#include "../src/media/codec.h"

TEST(MediaEncoder, Bitrate) {
    media::Encoder encoder;
    EXPECT_EQ(encoder.configure(128), 0);
}
