nextflow.enable.dsl = 2

params.input_bam = null
params.sample_sheet = null
params.reference = null
params.output_dir = "./results"
params.threads = 4
params.target_bed = null
params.singularity_image = "cnvkit.sif"


include { CNVKIT_TARGET } from "../modules/cnv_analysis/cnvkit.nf"
include { CNVKIT_REFERENCE } from "../modules/cnv_analysis/cnvkit.nf"
include { CNVKIT_ANALYSIS } from "../modules/cnv_analysis/cnvkit.nf"
include { CNVKIT_EXPORT } from "../modules/cnv_analysis/cnvkit.nf"

workflow {
    log.info "pipeline=${workflow.scriptName} out=${params.output_dir}"

        input_ch = channel.fromPath(params.input_bam)
        
        CNVKIT_TARGET(input_ch, params.target_bed)
        
        CNVKIT_REFERENCE(
            input_ch.collect(),
            CNVKIT_TARGET.out.targets
        )
        
        CNVKIT_ANALYSIS(
            input_ch.collect(),
            CNVKIT_REFERENCE.out.reference
        )
        
        CNVKIT_EXPORT(
            CNVKIT_ANALYSIS.out.cnr.collect(),
            CNVKIT_ANALYSIS.out.cns.collect()
        )
}
