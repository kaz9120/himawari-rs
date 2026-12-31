//! 大きい確保に、Linuxの大きいメモリページを使わせるアロケータ。
//!
//! 置換表と評価関数の重みは数十MB以上あり、番地がほぼ乱数で散る。
//! 4KiBのページではアドレス変換の表（TLB）に載り切らず、参照のたびに
//! 変換を待つ。2MiBのページにすると載る範囲が512倍になる。
//!
//! 多くの配布版は、`madvise` で頼んだ領域だけに大きいページを使う設定
//! （`/sys/kernel/mm/transparent_hugepage/enabled` が `madvise`）である。
//! 頼みが通らなくても普通のページで動くので、結果は見ない。

use std::alloc::{GlobalAlloc, Layout, System};
use std::ffi::{c_int, c_void};

/// これ以上の確保にだけ頼む。mallocの返す番地は2MiBに揃わないので、
/// 揃ったページが必ず1枚は入る大きさにする
const MIN_SIZE: usize = 4 << 20;
/// `madvise` の番地はページの境目でなければならない。x86-64は4KiB、
/// ARMは最大64KiBなので、大きいほうに合わせる
const PAGE: usize = 64 << 10;
/// asm-generic/mman-common.h の値
const MADV_HUGEPAGE: c_int = 14;

unsafe extern "C" {
    fn madvise(addr: *mut c_void, length: usize, advice: c_int) -> c_int;
}

/// 確保した領域のうち、ページの境目に揃う内側へ大きいページを頼む。
///
/// まだ触っていないページにだけすぐ効く。大きい確保はmallocがmmapで取り、
/// 0で埋める確保（calloc）もmmapなら触らないので、確保の直後に呼べばよい。
fn advise(ptr: *mut u8, size: usize) {
    if ptr.is_null() || size < MIN_SIZE {
        return;
    }
    let skip = ptr.addr().next_multiple_of(PAGE) - ptr.addr();
    let len = (size - skip) / PAGE * PAGE;
    // SAFETY: [skip, skip+len) は確保した領域の内側で、madviseは中身を変えない
    unsafe {
        madvise(ptr.add(skip).cast(), len, MADV_HUGEPAGE);
    }
}

pub struct HugePageAlloc;

// SAFETY: 確保と解放はすべてSystemへ渡す。adviseは中身も番地も変えない
unsafe impl GlobalAlloc for HugePageAlloc {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        // SAFETY: 呼び出し側の約束をそのままSystemへ渡す
        let p = unsafe { System.alloc(layout) };
        advise(p, layout.size());
        p
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        // SAFETY: 呼び出し側の約束をそのままSystemへ渡す
        let p = unsafe { System.alloc_zeroed(layout) };
        advise(p, layout.size());
        p
    }

    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        // SAFETY: 呼び出し側の約束をそのままSystemへ渡す
        let p = unsafe { System.realloc(ptr, layout, new_size) };
        advise(p, new_size);
        p
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        // SAFETY: 確保はどれもSystemが行ったものである
        unsafe { System.dealloc(ptr, layout) }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 大きい確保が0で埋まり、伸ばしても中身が残ること。
    #[test]
    fn large_allocation_keeps_contents() {
        for size in [MIN_SIZE - 1, MIN_SIZE, MIN_SIZE * 3 + 12_345] {
            let layout = Layout::from_size_align(size, 8).unwrap();
            // SAFETY: 確保した範囲だけを読み書きし、最後に同じ大きさで返す
            unsafe {
                let p = HugePageAlloc.alloc_zeroed(layout);
                assert!(!p.is_null());
                assert!((0..size).step_by(4096).all(|i| *p.add(i) == 0));
                p.write(1);
                p.add(size - 1).write(2);
                let q = HugePageAlloc.realloc(p, layout, size * 2);
                assert!(!q.is_null());
                assert_eq!((*q, *q.add(size - 1)), (1, 2));
                let grown = Layout::from_size_align(size * 2, 8).unwrap();
                HugePageAlloc.dealloc(q, grown);
            }
        }
    }
}
