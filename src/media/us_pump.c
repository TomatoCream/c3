// One non-blocking pass of the uSockets epoll loop.
//
// us_loop_run() blocks in epoll_wait(-1) and owns the thread. The benchmark
// writer wants to busy-spin on its own loop instead, so it calls this between
// sends: the same body as us_loop_run (eventing/epoll_kqueue.c) with a zero
// timeout. It relies on uSockets internals and must match the pinned version.
#include "libusockets.h"
#include "internal/internal.h"

#ifndef LIBUS_USE_EPOLL
#error "c3_us_loop_pump supports the epoll backend only"
#endif

#define GET_READY_POLL(loop, index) (struct us_poll_t *)loop->ready_polls[index].data.ptr

int c3_us_loop_pump(struct us_loop_t *loop) {
  us_internal_loop_pre(loop);
  loop->num_ready_polls = epoll_wait(loop->fd, loop->ready_polls, 1024, 0);
  for (loop->current_ready_poll = 0; loop->current_ready_poll < loop->num_ready_polls;
       loop->current_ready_poll++) {
    struct us_poll_t *poll = GET_READY_POLL(loop, loop->current_ready_poll);
    if (poll) {
      int events = loop->ready_polls[loop->current_ready_poll].events;
      int error = loop->ready_polls[loop->current_ready_poll].events & (EPOLLERR | EPOLLHUP);
      events &= us_poll_events(poll);
      if (events || error)
        us_internal_dispatch_ready_poll(poll, error, events);
    }
  }
  us_internal_loop_post(loop);
  return loop->num_ready_polls;
}
