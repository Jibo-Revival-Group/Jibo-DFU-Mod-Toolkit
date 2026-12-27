/* f_jibo_fast_read.c over a pretend USB controller: packets fill the queued OUT requests in order. */
#include "fast_read_harness.c"
#include <errno.h>
#include <stdlib.h>
typedef uint16_t u16;
#define __aligned(x) __attribute__((aligned(x)))
#define ARCH_DMA_MINALIGN 64
#define cpu_to_le16(x) (x)
#define USB_DT_INTERFACE_SIZE 9
#define USB_DT_INTERFACE 4
#define USB_CLASS_VENDOR_SPEC 0xff
#define USB_DT_ENDPOINT_SIZE 7
#define USB_DT_ENDPOINT 5
#define USB_DIR_IN 0x80
#define USB_DIR_OUT 0
#define USB_ENDPOINT_XFER_BULK 2
#define USB_SPEED_HIGH 3
#define IF_TYPE_MMC 0
struct usb_interface_descriptor { u8 bLength, bDescriptorType, bInterfaceNumber, bNumEndpoints, bInterfaceClass,
	bInterfaceSubClass, bInterfaceProtocol, iInterface; };
struct usb_endpoint_descriptor { u8 bLength, bDescriptorType, bEndpointAddress, bmAttributes; u16 wMaxPacketSize; };
struct usb_descriptor_header { u8 x; };
struct usb_string { u8 id; const char *s; };
struct usb_gadget_strings { u16 language; struct usb_string *strings; };
struct usb_ep;
struct usb_request { void *buf; unsigned int length, actual; int status; void *context;
	void (*complete)(struct usb_ep *, struct usb_request *); };
struct usb_ep { struct usb_request *q[8]; int n; void *driver_data; };
struct usb_gadget { int speed; };
struct usb_composite_dev { struct usb_gadget *gadget; };
struct usb_configuration { struct usb_composite_dev *cdev; };
struct usb_function { const char *name; struct usb_configuration *config;
	struct usb_descriptor_header **descriptors, **hs_descriptors; struct usb_gadget_strings **strings;
	int (*bind)(struct usb_configuration *, struct usb_function *);
	void (*unbind)(struct usb_configuration *, struct usb_function *);
	int (*set_alt)(struct usb_function *, unsigned, unsigned); void (*disable)(struct usb_function *); };
struct mmc { struct blk_desc block_dev; };
static struct usb_ep eps[2];	/* 0 IN, 1 OUT */
static struct usb_function *function;
static struct mmc *find_mmc_device(int n) { return (struct mmc *)&dev; }
static int mmc_init(struct mmc *m) { return 0; }
static int blk_select_hwpart_devnum(int a, int b, int c) { return 0; }
static int usb_ep_queue(struct usb_ep *ep, struct usb_request *r, int f)
{ r->actual = 0; r->status = 0; ep->q[ep->n++] = r; return 0; }
static int usb_ep_dequeue(struct usb_ep *ep, struct usb_request *r) { return 0; }
static int usb_ep_enable(struct usb_ep *ep, const struct usb_endpoint_descriptor *d) { return 0; }
static int usb_ep_disable(struct usb_ep *ep) { ep->n = 0; return 0; }
static struct usb_request *usb_ep_alloc_request(struct usb_ep *ep, int f) { return calloc(1, sizeof(struct usb_request)); }
static void usb_ep_free_request(struct usb_ep *ep, struct usb_request *r) { free(r); }
static struct usb_ep *usb_ep_autoconfig(struct usb_gadget *g, struct usb_endpoint_descriptor *d)
{ return &eps[!(d->bEndpointAddress & USB_DIR_IN)]; }
static int gadget_is_dualspeed(struct usb_gadget *g) { return 1; }
static int usb_string_id(struct usb_composite_dev *c) { return 5; }
static int usb_interface_id(struct usb_configuration *c, struct usb_function *f) { return 1; }
static int usb_add_function(struct usb_configuration *c, struct usb_function *f)
{ function = f; f->config = c; return f->bind(c, f); }
#include "f_jibo_fast_read.c"

static struct usb_request *done(struct usb_ep *ep)
{
	struct usb_request *r = ep->q[0];

	memmove(ep->q, ep->q + 1, --ep->n * sizeof(r));
	return r;
}

int gadget_begin(void)
{
	static struct usb_gadget g = { USB_SPEED_HIGH };
	static struct usb_composite_dev cdev = { &g };
	static struct usb_configuration c = { &cdev };

	return jibo_fast_read_add(&c) || function->set_alt(function, 1, 0);
}

/* One bulk OUT packet; 0 if no request is queued (the host keeps waiting). */
int gadget_out(const u8 *data, unsigned int len)
{
	struct usb_request *r;

	if (!eps[1].n)
		return 0;
	r = eps[1].q[0];
	memcpy((u8 *)r->buf + r->actual, data, len);
	r->actual += len;
	if (len < 512 || r->actual == r->length) {
		done(&eps[1]);
		r->complete(&eps[1], r);
	}
	return 1;
}

/* The next bulk IN transfer, or 0 if Jibo has nothing to send. */
unsigned int gadget_in(u8 *out)
{
	struct usb_request *r;
	unsigned int len;

	if (!eps[0].n)
		return 0;
	r = done(&eps[0]);
	len = r->length;
	memcpy(out, r->buf, len);
	r->complete(&eps[0], r);
	return len;
}
