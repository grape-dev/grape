<template>
  <div v-for="group in groups" :key="group.title_key || group.title" class="gw-field-row">
    <label v-for="field in group.fields" :key="field.name" class="gw-field">
      <span>{{ fieldLabel(field) }} <em v-if="field.required">*</em></span>
      <div v-if="field.type === 'bool'" class="gw-check-control">
        <input type="checkbox" v-model="model[field.name]" />
      </div>
      <input v-else-if="field.type === 'number'" type="number" class="ipt" v-model.number="model[field.name]" />
      <select v-else-if="field.type === 'select'" class="ipt" v-model="model[field.name]">
        <option v-for="opt in field.options || []" :key="opt.value" :value="opt.value">{{ optionLabel(opt) }}</option>
      </select>
      <textarea v-else-if="field.type === 'textarea'" class="ipt gw-textarea" v-model="model[field.name]" :placeholder="fieldPlaceholder(field)"></textarea>
      <input v-else class="ipt" v-model="model[field.name]" :placeholder="fieldPlaceholder(field)" />
      <small v-if="fieldHelp(field)" class="gw-hint">{{ fieldHelp(field) }}</small>
    </label>
  </div>
</template>

<script setup>
import {
  schemaFieldLabel as fieldLabel,
  schemaFieldHelp as fieldHelp,
  schemaFieldPlaceholder as fieldPlaceholder,
  schemaOptionLabel as optionLabel,
} from '../../../composables/adminPlatformFields.js'
const props = defineProps(['groups', 'model'])
</script>

<style scoped>
.gw-hint{display:block;margin-top:4px;color:var(--gw-text-3);font-size:12px;line-height:1.4}
</style>
