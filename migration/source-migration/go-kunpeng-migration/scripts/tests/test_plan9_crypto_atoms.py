"""Functional known answers for the emitted software rounds. Run on the target ARM64 Go."""

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import plan9_atoms as atoms

# V0..V3 hold four source XMM values. GF instructions deliberately share a
# matrix with the result in one case, and exercise a zero destination mask.
CASES = (
    ("aesRound", "V98", "AESENC", ["X1", "X0"], 0),
    ("aesInvMix", "V98", "AESIMC", ["X0", "X0"], 0),
    ("aesAssist", "V99", "AESKEYGENASSIST", ["$1", "X0", "X0"], 0),
    ("shaPair", "V100", "SHA256RNDS2", ["X0", "X1", "X2"], 2),
    ("gfInv", "V104", "VGF2P8AFFINEINVQB", ["$99", "X1", "X2", "K1", "X1"], 1),
    ("gfZero", "V103", "VGF2P8AFFINEQB.Z", ["$99", "X1", "X2", "K1", "X3"], 3),
    ("carryless", "V97", "PCLMULQDQ", ["$1", "X1", "X0"], 0),
)


def write_host(root):
    declarations = ["package bitscheck", "type frame struct { X [4][16]byte; K uint64; Out [16]byte }"]
    asm = ['#include "textflag.h"']
    for name, corpus, op, args, dst in CASES:
        choices = [r for r in atoms.match_instruction(op, args) if corpus in r["corpus_ids"]]
        if len(choices) != 1:
            raise ValueError(f"{name}: expected one {corpus} source form, got {choices}")
        form = choices[0]
        bindings = atoms.case_bindings()
        evidence = {
            k: "ARM64 ABI0 host with independent ordinary input registers, private scratch and recorded expected output."
            for k in form["requires"]
        }
        body = atoms.emit_atom(form["rule_id"], op, args, bindings, evidence)
        declarations.append(f"func {name}(f *frame)")
        asm.extend([f"TEXT ·{name}(SB), NOSPLIT, $0-8", "MOVD f+0(FP), R6"])
        for i in range(4):
            asm.extend([f"ADD ${i * 16}, R6, R5", f"VLD1 (R5), [{bindings['X' + str(i)]}.B16]"])
        asm.extend(
            [
                "MOVD 64(R6), " + bindings["K1"],
                *body,
                "MOVD f+0(FP), R6",
                "ADD $72, R6, R5",
                f"VST1 [{bindings['X' + str(dst)]}.B16], (R5)",
                "RET",
            ]
        )
    (root / "go.mod").write_text("module bitscheck\n\ngo 1.20\n")
    (root / "atoms_arm64.go").write_text("\n".join(declarations) + "\n")
    (root / "atoms_arm64.s").write_text("\n".join(asm) + "\n")
    (root / "atoms_arm64_test.go").write_text(GO_TEST)


GO_TEST = r"""package bitscheck

import (
    "crypto/sha256"
    "encoding/binary"
    "encoding/hex"
    "math/bits"
    "testing"
)

func bytes16(s string) (a [16]byte) {
    b,err:=hex.DecodeString(s)
    if err!=nil || len(b)!=len(a) { panic(s) }
    copy(a[:],b)
    return
}

func TestAESKnownRound(t *testing.T) {
    // FIPS 197, AES-128 example after AddRoundKey, and the first expanded round key.
    var f frame
    f.X[0]=bytes16("00102030405060708090a0b0c0d0e0f0")
    f.X[1]=bytes16("d6aa74fdd2af72fadaa678f1d6ab76fe")
    aesRound(&f)
    if f.Out!=bytes16("89d810e8855ace682d1843d8cb128fe4") { t.Fatalf("AES round: %x",f.Out) }
    f.X[0]=bytes16("5f72641557f5bc92f7be3b291db9f91a")
    aesInvMix(&f)
    if f.Out!=bytes16("6353e08c0960e104cd70b751bacad0e7") { t.Fatalf("inverse mix: %x",f.Out) }
    f.X[0]=bytes16("000102030405060708090a0b0c0d0e0f")
    aesAssist(&f)
    if f.Out!=bytes16("f26b6fc56a6fc5f2fed7ab76d6ab76fe") { t.Fatalf("assist, little endian dwords: %x",f.Out) }
}

var iv=[8]uint32{0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19}
var k=[64]uint32{
0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2}

func TestSHAAsDigest(t *testing.T) {
    for _,msg:=range []string{"","abc","flags, rotations, source ordering and wraparound"} {
        var block [64]byte
        copy(block[:],msg);block[len(msg)]=0x80
        binary.BigEndian.PutUint64(block[56:],uint64(len(msg))*8)
        var w [64]uint32
        for i:=0;i<16;i++ { w[i]=binary.BigEndian.Uint32(block[4*i:]) }
        for i:=16;i<64;i++ {
            a,b:=w[i-15],w[i-2]
            s:=bits.RotateLeft32(a,-7)^bits.RotateLeft32(a,-18)^(a>>3)
            v:=bits.RotateLeft32(b,-17)^bits.RotateLeft32(b,-19)^(b>>10)
            w[i]=w[i-16]+s+w[i-7]+v
        }
        var f frame
        for lane,j:=range []int{5,4,1,0} { binary.LittleEndian.PutUint32(f.X[1][4*lane:],iv[j]) }
        for lane,j:=range []int{7,6,3,2} { binary.LittleEndian.PutUint32(f.X[2][4*lane:],iv[j]) }
        for i:=0;i<64;i+=2{
            binary.LittleEndian.PutUint32(f.X[0][:],w[i]+k[i]);binary.LittleEndian.PutUint32(f.X[0][4:],w[i+1]+k[i+1])
            shaPair(&f);f.X[1],f.X[2]=f.Out,f.X[1]
        }
        var out [32]byte
        for bank,order:=range [][]int{{5,4,1,0},{7,6,3,2}} {
            for lane,j:=range order { binary.BigEndian.PutUint32(out[4*j:],iv[j]+binary.LittleEndian.Uint32(f.X[bank+1][4*lane:])) }
        }
        if want:=sha256.Sum256([]byte(msg));want!=out { t.Fatalf("SHA256 pair rounds(%q): got %x want %x",msg,out,want) }
    }
}

// Independent polynomial long division reference, including inverse(0) convention.
func fieldProduct(a,b byte) byte {
    var p uint16
    for i:=0;i<8;i++{ if a&(1<<i)!=0 { p^=uint16(b)<<i } }
    for i:=14;i>=8;i--{ if p&(1<<i)!=0 { p^=uint16(0x11b)<<(i-8) } }
    return byte(p)
}
func invert(x byte) byte{
    if x==0{return 0};for i:=1;i<256;i++{if fieldProduct(x,byte(i))==1{return byte(i)}};panic("no inverse")
}
func TestGFMaskAndEndian(t *testing.T) {
    for start:=0;start<256;start+=16{
        for _,mask:=range []uint64{0,0x9366,0xffff}{
            var f frame;f.K=mask
            for i:=0;i<16;i++ {
                // Identity matrix in the first qword. Bit reversal in the second.
                if i<8 { f.X[1][i]=1<<uint(7-i) } else { f.X[1][i]=1<<uint(i-8) }
                f.X[2][i]=byte(i+start);f.X[3][i]=0x99
            }
            gfInv(&f)
            for i,x:=range f.X[2] {
                want:=invert(x);if i>=8 { want=bits.Reverse8(want) };want^=0x63
                if mask&(1<<i)==0 { want=f.X[1][i] }
                if f.Out[i]!=want { t.Fatalf("GF inverse merge x=%x lane=%d got=%x want=%x",x,i,f.Out[i],want) }
            }
            gfZero(&f)
            for i,x:=range f.X[2] {
                want:=x;if i>=8 { want=bits.Reverse8(want) };want^=0x63
                if mask&(1<<i)==0 { want=0 }
                if f.Out[i]!=want { t.Fatalf("GF zero x=%x lane=%d got=%x want=%x",x,i,f.Out[i],want) }
            }
        }
    }
}
func TestCarrylessHighHalf(t *testing.T) {
    var f frame
    binary.LittleEndian.PutUint64(f.X[0][:],0x01234567)
    binary.LittleEndian.PutUint64(f.X[0][8:],1<<63)
    binary.LittleEndian.PutUint64(f.X[1][:],3)
    binary.LittleEndian.PutUint64(f.X[1][8:],7)
    carryless(&f)
    lo,hi:=binary.LittleEndian.Uint64(f.Out[:]),binary.LittleEndian.Uint64(f.Out[8:])
    if lo!=1<<63 || hi!=1 { t.Fatalf("carryless product: %x:%016x",hi,lo) }
}
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--go", default="go")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="plan9-atom-vectors-") as tmp:
        root = Path(tmp)
        write_host(root)
        subprocess.run(
            [args.go, "test", "-count=1", "-v", "."],
            cwd=root,
            env={**os.environ, "GOOS": "linux", "GOARCH": "arm64", "CGO_ENABLED": "0", "GOWORK": "off"},
            check=True,
        )


if __name__ == "__main__":
    main()
