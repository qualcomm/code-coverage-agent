// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

/* Synthetic storage API; its Storage_ prefix overlaps the storage codec. */
#ifndef STORAGE_API_H
#define STORAGE_API_H

int Storage_open(const char *path);
int Storage_close(int handle);

#endif /* STORAGE_API_H */
