.syntax unified
.cpu cortex-m7
.thumb

.global g_pfnVectors
.global Reset_Handler
.global Default_Handler
.global TIM6_DAC_IRQHandler
.weak USART1_IRQHandler
.thumb_set USART1_IRQHandler, Default_Handler
.extern main

.section .isr_vector,"a",%progbits
.type g_pfnVectors, %object
g_pfnVectors:
    .word _estack
    .word Reset_Handler
    .rept 14
    .word Default_Handler
    .endr
    .rept 37
    .word Default_Handler
    .endr
    .word USART1_IRQHandler
    .rept 16
    .word Default_Handler
    .endr
    .word TIM6_DAC_IRQHandler
    .rept 73
    .word Default_Handler
    .endr
.size g_pfnVectors, .-g_pfnVectors

.section .text.Reset_Handler,"ax",%progbits
.type Reset_Handler, %function
Reset_Handler:
    ldr r0, =_sidata
    ldr r1, =_sdata
    ldr r2, =_edata
1:
    cmp r1, r2
    bcs 2f
    ldr r3, [r0], #4
    str r3, [r1], #4
    b 1b
2:
    ldr r1, =_sbss
    ldr r2, =_ebss
    movs r3, #0
3:
    cmp r1, r2
    bcs 4f
    str r3, [r1], #4
    b 3b
4:
    bl main
5:
    b 5b
.size Reset_Handler, .-Reset_Handler

.section .text.Default_Handler,"ax",%progbits
.type Default_Handler, %function
Default_Handler:
    b Default_Handler
.size Default_Handler, .-Default_Handler
