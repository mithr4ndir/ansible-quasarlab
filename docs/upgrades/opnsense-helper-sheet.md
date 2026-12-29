# New router: instructions for the helper

**Done 2026-12-28. Do not follow this sheet again:** both routers are in use now.

Print this page. Chris is on the phone with you for every step. Do only what
the step says. If anything looks different from what is written, stop and
tell Chris.

**Two routers, both small black metal boxes with four network sockets.**
Put a sticker on each before you start:

- **OLD**: the router that runs the internet today. Its cables stay in until phase B.
- **NEW**: the spare router. Phase A happens on this one only.

The sockets on the front are printed **WAN**, **LAN**, **OPT1** and
**OPT2**. Only WAN and LAN are used. Before phase A, send Chris a phone photo of the
front of both routers.

## Phase A: prepare the NEW router (about 30 minutes)

**NO NETWORK CABLES INTO THE NEW ROUTER UNTIL IT HAS FINISHED AND TURNED
ITSELF OFF, AND CHRIS HAS SAID "OK". ONLY THE POWER CABLE AND THE USB STICK.**

1. Chris tells you when the USB stick is ready. Take the stick out of the big
   server (the one Chris tells you, "pve").
2. The NEW router: make sure **no network cable** is plugged into it. Power
   cable plugged in, but the router off (light off).
3. Push the USB stick into a USB socket on the NEW router.
4. Press the power button on the NEW router once. The light comes on.
5. Wait. Do not touch anything. Note the time. It takes between 5 and 20
   minutes.
6. When the light goes **off by itself**, tell Chris the time.
   - If the light is still on after 30 minutes: tell Chris. If a screen is
     connected and shows a menu with "pfSense" and "Enter an option", tell
     Chris that too. Then hold the power button for 5 seconds until the light
     goes off. Still no cables.
7. Pull the USB stick out of the NEW router. Push it back into the server
   ("pve") where it was. Chris checks that the copy worked. **Wait for Chris
   to say OK.**
8. Only after Chris says OK: one network cable from the NEW router's socket
   **LAN** to a free socket on the switch (the box with many sockets). A
   second cable from the NEW router's socket **WAN** to another free socket
   on the switch.
9. Press the power button on the NEW router once. The light comes on. Chris
   checks from far away. Leave it on.

## Phase B: switch to the NEW router (another day, about 20 minutes)

The internet goes off for about 10 minutes. Chris will call first.

1. Chris turns the OLD router off from far away. Wait until the OLD router's
   light is **off**, or 3 minutes if it stays on. Tell Chris.
2. On the NEW router, pull the cable out of socket **WAN** (the one going to
   the switch). Leave it hanging.
3. On the OLD router, pull the cable out of socket **WAN**. This is the cable
   that goes to the internet box (the modem).
4. Push that modem cable into socket **WAN** on the NEW router.
5. Wait. Chris checks. This takes up to 15 minutes. Do not touch anything.

### If Chris says "go back" (or 15 minutes pass and Chris has not called)

1. Hold the NEW router's power button for 5 seconds until its light goes off.
   (It may already be off: it turns itself off when Chris cannot reach it.)
2. Pull the modem cable out of the NEW router's socket **WAN** and push it
   back into socket **WAN** on the OLD router.
3. Press the power button on the OLD router once.
4. The internet is back in about 3 minutes. Tell Chris.

---

# Router nuevo: instrucciones para la ayudante

Imprime esta hoja. Chris está al teléfono contigo en cada paso. Haz solo lo
que dice el paso. Si algo se ve distinto a lo escrito, para y avísale a Chris.

**Dos routers, las dos son cajitas negras de metal con cuatro enchufes de
red.** Pon una etiqueta a cada una antes de empezar:

- **VIEJO**: el router que da internet hoy. Sus cables se quedan puestos hasta la fase B.
- **NUEVO**: el router de repuesto. La fase A se hace solo en este.

Los enchufes del frente tienen impreso **WAN**, **LAN**, **OPT1** y **OPT2**.
Solo se usan WAN y LAN. Antes de la fase A, mándale a Chris una foto con el
móvil del frente de los dos routers.

## Fase A: preparar el router NUEVO (unos 30 minutos)

**NINGÚN CABLE DE RED EN EL ROUTER NUEVO HASTA QUE TERMINE Y SE APAGUE SOLO,
Y CHRIS DIGA "OK". SOLO EL CABLE DE CORRIENTE Y LA MEMORIA USB.**

1. Chris te avisa cuando la memoria USB está lista. Saca la memoria del
   servidor grande (el que te diga Chris, "pve").
2. El router NUEVO: comprueba que **no tiene ningún cable de red**. El cable
   de corriente puesto, pero el router apagado (luz apagada).
3. Mete la memoria USB en un enchufe USB del router NUEVO.
4. Aprieta una vez el botón de encendido del router NUEVO. La luz se enciende.
5. Espera. No toques nada. Apunta la hora. Tarda entre 5 y 20 minutos.
6. Cuando la luz se **apague sola**, dile la hora a Chris.
   - Si la luz sigue encendida después de 30 minutos: avísale a Chris. Si hay
     una pantalla conectada y muestra un menú con "pfSense" y "Enter an
     option", díselo también. Luego mantén apretado el botón de encendido 5
     segundos hasta que se apague la luz. Sigue sin cables.
7. Saca la memoria USB del router NUEVO. Vuelve a meterla en el servidor
   ("pve") donde estaba. Chris comprueba que la copia salió bien. **Espera a
   que Chris diga OK.**
8. Solo cuando Chris diga OK: un cable de red del enchufe **LAN** del router
   NUEVO a un enchufe libre del switch (la caja con muchos enchufes). Un
   segundo cable del enchufe **WAN** del router NUEVO a otro enchufe libre
   del switch.
9. Aprieta una vez el botón de encendido del router NUEVO. La luz se enciende.
   Chris lo revisa desde lejos. Déjalo encendido.

## Fase B: cambiar al router NUEVO (otro día, unos 20 minutos)

El internet se corta unos 10 minutos. Chris llama antes.

1. Chris apaga el router VIEJO desde lejos. Espera a que la luz del router
   VIEJO esté **apagada**, o 3 minutos si sigue encendida. Avísale a Chris.
2. En el router NUEVO, saca el cable del enchufe **WAN** (el que va al
   switch). Déjalo colgando.
3. En el router VIEJO, saca el cable del enchufe **WAN**. Es el cable que va
   a la caja del internet (el módem).
4. Mete ese cable del módem en el enchufe **WAN** del router NUEVO.
5. Espera. Chris lo revisa. Tarda hasta 15 minutos. No toques nada.

### Si Chris dice "vuelve atrás" (o pasan 15 minutos y Chris no ha llamado)

1. Mantén apretado el botón de encendido del router NUEVO 5 segundos hasta que
   se apague la luz. (Puede que ya esté apagado: se apaga solo cuando Chris no
   lo alcanza.)
2. Saca el cable del módem del enchufe **WAN** del router NUEVO y vuelve a
   meterlo en el enchufe **WAN** del router VIEJO.
3. Aprieta una vez el botón de encendido del router VIEJO.
4. El internet vuelve en unos 3 minutos. Avísale a Chris.

---

For Chris only, not a step: this sheet goes with writer image `writer-fw4b.img`, sha256 `db4abc6ecccabf5ce71a98fc305a0ab671337a81cae0b94e872c8a7c22e3130f` (opnsense-spare-cutover.md, section 3). Check the stick was written from that file before phase A.
