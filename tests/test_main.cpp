#include <cassert>
#include <iostream>

int add(int a, int b);

int main() {
  // Example test — replace with your own.
  assert(add(1, 1) == 2);
  assert(add(-3, 5) == 2);
  std::cout << "All tests passed." << std::endl;
  return 0;
}
