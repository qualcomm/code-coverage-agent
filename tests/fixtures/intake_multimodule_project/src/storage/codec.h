// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

/* Synthetic storage codec; shares its filename and Codec_reset with media. */
#ifndef STORAGE_CODEC_H
#define STORAGE_CODEC_H

int Codec_reset(int handle);
int Storage_codecFlush(int handle);

#endif /* STORAGE_CODEC_H */
