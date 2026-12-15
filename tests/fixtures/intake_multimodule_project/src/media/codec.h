// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

// Synthetic media codec; shares its filename and Codec_reset with storage.
#pragma once

namespace media {

int Codec_reset(int handle);

class Encoder {
 public:
  int configure(int bitrate);
  int configure(const char *profile);

 private:
  void applyDefaults();
};

}  // namespace media
