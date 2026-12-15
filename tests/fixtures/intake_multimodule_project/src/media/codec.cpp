// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include "codec.h"

namespace media {

int Codec_reset(int handle) {
  return handle >= 0 ? 0 : -1;
}

int Encoder::configure(int bitrate) {
  applyDefaults();
  return bitrate > 0 ? 0 : -1;
}

int Encoder::configure(const char *profile) {
  return profile ? 0 : -1;
}

void Encoder::applyDefaults() {}

}  // namespace media
