module ExpectoSample.Tests.CalculatorTests

open Expecto

let add a b = a + b
let divide a b = a / b

[<Tests>]
let calculator =
    testList "calculator" [
        test "add passes" { Expect.equal (add 1 2) 3 "the sum" }
        test "add fails" { Expect.equal (add 2 2) 5 "the sum" }
        testCase "skipped" (fun () -> skiptest "not today")
        testList "divide" [
            test "2 by 1" { Expect.equal (divide 2 1) 2 "the quotient" }
            test "4 by 2" { Expect.equal (divide 4 2) 3 "the quotient" }
        ]
        test "throws" { divide 1 0 |> ignore }
    ]

[<Tests>]
let greeter = testList "greeter" [ test "greets" { Expect.equal ("hi " + "x") "hi x" "the greeting" } ]
