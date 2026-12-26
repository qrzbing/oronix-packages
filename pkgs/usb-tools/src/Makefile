CC ?= cc
CFLAGS ?= -std=c11 -O2 -Wall -Wextra -Werror

BINS := oronix-usb oronix-usb-serial oronix-usb-flash
TESTS := test_oronix_usb test_oronix_usb_serial test_oronix_usb_flash

.PHONY: all test clean

all: $(BINS)

oronix-usb: oronix-usb.c jx_vusb_proto.h
	$(CC) $(CFLAGS) -o $@ oronix-usb.c

oronix-usb-serial: oronix-usb-serial.c
	$(CC) $(CFLAGS) -pthread -o $@ oronix-usb-serial.c

oronix-usb-flash: oronix-usb-flash.c
	$(CC) $(CFLAGS) -o $@ oronix-usb-flash.c

test_oronix_usb: test_oronix_usb.c jx_vusb_proto.h
	$(CC) $(CFLAGS) -pthread -o $@ test_oronix_usb.c

test_oronix_usb_serial: test_oronix_usb_serial.c oronix-usb-serial.c
	$(CC) $(CFLAGS) -pthread -o $@ test_oronix_usb_serial.c

test_oronix_usb_flash: test_oronix_usb_flash.c oronix-usb-flash.c
	$(CC) $(CFLAGS) -o $@ test_oronix_usb_flash.c

test: $(BINS) $(TESTS)
	./test_oronix_usb
	./test_oronix_usb_serial
	./test_oronix_usb_flash

clean:
	rm -f $(BINS) $(TESTS) *.o
