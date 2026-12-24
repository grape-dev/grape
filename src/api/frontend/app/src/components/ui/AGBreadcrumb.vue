<template>
  <nav v-if="items && items.length" class="wb-crumb" aria-label="Breadcrumb" role="navigation">
    <ol role="list">
      <li v-for="(item, i) in items" :key="i" class="wb-crumb__item" role="listitem">
        <template v-if="i < items.length - 1">
          <span
            v-if="item.onClick"
            class="wb-crumb__inner is-link"
            role="link"
            tabindex="0"
            @click="item.onClick()"
            @keydown.enter.prevent="item.onClick()"
            @keydown.space.prevent="item.onClick()"
            >{{ item.label }}</span
          >
          <span v-else class="wb-crumb__inner">{{ item.label }}</span>
          <span class="wb-crumb__sep" aria-hidden="true">/</span>
        </template>
        <span v-else class="wb-crumb__inner" aria-current="page">{{ item.label }}</span>
      </li>
    </ol>
  </nav>
</template>

<script setup>
defineProps({
  items: { type: Array, default: () => [] },
})
</script>
