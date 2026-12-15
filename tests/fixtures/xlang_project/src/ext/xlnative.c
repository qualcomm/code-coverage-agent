// Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
// SPDX-License-Identifier: BSD-3-Clause-Clear

#include <Python.h>
#include "../public_api.h"

static PyObject *py_reset(PyObject *self, PyObject *args)
{
    Xl_reset();
    Py_RETURN_NONE;
}

static PyMethodDef XlMethods[] = {
    {"reset", py_reset, METH_VARARGS, "Reset the library."},
    {NULL, NULL, 0, NULL},
};

static struct PyModuleDef xlnative_module = {PyModuleDef_HEAD_INIT, "xlnative", NULL, -1, XlMethods};

PyMODINIT_FUNC PyInit_xlnative(void)
{
    return PyModule_Create(&xlnative_module);
}
