# sample_c_project

A small invented C project used only by the real CodeGraph verification script.
It contains two exported `ExampleApi_` APIs, an internal helper, a separate C
caller, and GoogleTest cases that directly cover both APIs. A real CodeGraph
CLI must create `.codegraph/codegraph.db` from this source; no fake graph
adapter is involved. The verification script confirms a frozen plan, runs
coverage analysis, and checks both direct coverage results and the completed
artifact hash.
